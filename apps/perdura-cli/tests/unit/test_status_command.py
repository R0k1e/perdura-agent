"""Current status through the actual CLI without read-side mutation."""

from __future__ import annotations

import json
from os import getpid
from pathlib import Path
from time import time
from urllib.parse import urlparse

import pytest
from perdura import __main__ as cli_entrypoint
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import PERDURA_DASHBOARD_PORT_ENV
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
    inspect_instance_store_generation_sync,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.infra.runtime.sandbox_mode import (
    host_sandbox_mode,
    record_host_sandbox_mode,
)
from perdura.infra.setup.runtime_checks import instance_store_check


@pytest.fixture(autouse=True)
def isolated_status_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))


def test_status_does_not_create_a_missing_instance(tmp_path, capsys):
    instance = tmp_path / "missing-parent" / "instance"
    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["instance_dir"] == str(instance)
    assert payload["host"]["state"] == "not_held"
    assert not instance.parent.exists()


@pytest.mark.parametrize(
    "recorded", ["{invalid", '{"state":"ready","sandbox":{"state":"sandboxed"}}', None]
)
def test_status_ignores_old_diagnostics_and_preserves_selected_bytes(
    tmp_path, capsys, recorded
):
    instance = tmp_path / "instance"
    instance.mkdir()
    status_file = instance / "runtime_status.json"
    if recorded is None:
        status_file.mkdir()
    else:
        status_file.write_text(recorded)
    events = instance / "activation_events.jsonl"
    events.write_bytes(b"historical local events\n")
    before = {
        path.relative_to(instance): path.read_bytes()
        for path in instance.rglob("*")
        if path.is_file()
    }
    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["host"]["state"] == "not_held"
    assert payload["host"]["health"] == "not_running"
    assert payload["sandbox"]["state"] == "unknown"
    after = {
        path.relative_to(instance): path.read_bytes()
        for path in instance.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert not instance_lock_path(instance).exists()


@pytest.mark.parametrize("display_port", [None, 8991])
def test_status_observes_the_selected_live_holder_without_probing(
    tmp_path, capsys, display_port
):
    instance = tmp_path / "instance"
    holder = InstanceLockHolder(
        pid=getpid(),
        started_at=time(),
        runtime_id="selected-host",
        listen_origin="http://127.0.0.1:8549",
    )
    lock = instance_lock_path(instance)
    arguments = ["--instance", str(instance), "status", "--json"]
    if display_port is not None:
        arguments.extend(["--port", str(display_port)])
    with InstanceLock(path=lock, holder=holder):
        before = lock.read_bytes()
        assert cli_entrypoint.main(arguments) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["host"]["state"] == "held"
        assert payload["host"]["holder"]["runtime_id"] == holder.runtime_id
        assert payload["dashboard"]["running_origin"] == holder.listen_origin
        assert urlparse(payload["dashboard"]["url"]).port == (display_port or 8549)
        assert lock.read_bytes() == before
        assert not instance.exists()
    assert cli_entrypoint.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["host"]["state"] == "not_held"


def test_status_without_a_host_reports_the_port_a_start_would_bind(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv(PERDURA_DASHBOARD_PORT_ENV, "8977")
    instance = tmp_path / "instance"

    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["host"]["state"] == "not_held"
    assert urlparse(payload["dashboard"]["url"]).port == 8977
    assert urlparse(payload["dashboard"]["setup_url"]).port == 8977

    assert cli_entrypoint.main(["--instance", str(instance), "status"]) == 0
    summary = capsys.readouterr().out.splitlines()
    dashboard = next(line for line in summary if line.startswith("Dashboard: "))
    assert urlparse(dashboard.removeprefix("Dashboard: ")).port == 8977


@pytest.mark.parametrize(
    "malformation",
    ["json", "invalid-port", "invalid-ipv6", "out-of-range-port", "unknown-field"],
)
def test_status_reports_unknown_when_held_lock_metadata_is_unreadable(
    tmp_path, capsys, malformation
):
    instance = tmp_path / "instance"
    lock = instance_lock_path(instance)
    holder = InstanceLockHolder(
        pid=getpid(), started_at=time(), runtime_id="unknown-host"
    )
    with InstanceLock(path=lock, holder=holder):
        metadata = holder.model_dump(mode="json")
        if malformation == "invalid-port":
            metadata["listen_origin"] = "http://127.0.0.1:bogus"
        elif malformation == "invalid-ipv6":
            metadata["listen_origin"] = "http://[::1"
        elif malformation == "out-of-range-port":
            metadata["listen_origin"] = "http://127.0.0.1:65536"
        elif malformation == "unknown-field":
            metadata["unexpected_field"] = "unrecognized"
        retained = "{invalid" if malformation == "json" else json.dumps(metadata)
        lock.write_text(retained)
        assert (
            cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
        )
        assert json.loads(capsys.readouterr().out)["host"]["state"] == "unknown"
        assert lock.read_text() == retained


def test_status_and_self_check_share_the_generation_refusal_recovery(tmp_path, capsys):
    instance = tmp_path / "instance"
    marker = instance / "runtime_state"
    marker.mkdir(parents=True)
    evidence = marker / "keep.txt"
    evidence.write_bytes(b"retained")
    with pytest.raises(InstanceStoreGenerationRejected) as rejected:
        inspect_instance_store_generation_sync(instance)
    check = instance_store_check(instance)
    assert cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
    store = json.loads(capsys.readouterr().out)["instance_store"]
    assert store["status"] == "failed"
    assert store["fix"] == check.fix == rejected.value.recovery
    assert evidence.read_bytes() == b"retained"
    assert not instance_lock_path(instance).exists()


@pytest.mark.parametrize("recorded_by", ["selected-host", "earlier-host"])
def test_status_reports_the_sandbox_mode_only_its_live_host_recorded(
    tmp_path, capsys, recorded_by
):
    instance = tmp_path / "instance"
    holder = InstanceLockHolder(
        pid=getpid(),
        started_at=time(),
        runtime_id="selected-host",
        listen_origin="http://127.0.0.1:8549",
    )
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        isolation_released=True,
        guarantees=(),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.PROBE_FAILED,
            detail="bwrap complete profile probe failed",
        ),
    )
    record_host_sandbox_mode(
        instance, host_sandbox_mode(boundary, runtime_id=recorded_by)
    )
    with InstanceLock(path=instance_lock_path(instance), holder=holder):
        assert (
            cli_entrypoint.main(["--instance", str(instance), "status", "--json"]) == 0
        )
        sandbox = json.loads(capsys.readouterr().out)["sandbox"]
    if recorded_by == holder.runtime_id:
        assert sandbox["state"] == "inactive"
        assert sandbox["backend"] == "managed_process"
        assert str(sandbox["reason"]).startswith("probe_failed")
    else:
        assert sandbox == {"state": "unknown"}
