"""Operator reads share committed state; offline writers refuse an owned Instance."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from time import time

import pytest
from perdura import __main__ as cli_entrypoint
from perdura.cli import app as cli
from perdura.cli.composition import startup
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)

pytestmark = pytest.mark.contract_family("cli.public")


def test_settings_get_reads_committed_settings_while_instance_is_owned(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "instance"
    prefix = ["--instance", str(instance_root)]
    assert cli_entrypoint.main([*prefix, "settings", "set", "--seed", "731"]) == 0
    committed = json.loads(capsys.readouterr().out)
    lock = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=InstanceLockHolder(
            pid=os.getpid(), started_at=time(), runtime_id="test-reader"
        ),
    )
    lock.acquire()
    try:
        code = cli_entrypoint.main([*prefix, "settings", "get"])
    finally:
        lock.release()
    assert code == 0
    assert json.loads(capsys.readouterr().out) == committed


@pytest.mark.parametrize(
    "command",
    (
        ["settings", "set", "--seed", "17"],
        [
            "provider",
            "set",
            "--protocol",
            "openai",
            "--model",
            "test-model",
            "--model-id",
            "primary",
            "--api-key-env",
            "CLI_TEST_API_KEY",
            "--default",
        ],
        ["run", "2+2", "--model", "primary", "--mcp-servers", "[]"],
    ),
    ids=("settings-write", "provider-write", "local-run"),
)
def test_offline_commands_refuse_owned_instance_with_operator_action(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
) -> None:
    instance_root = tmp_path / "instance"
    prefix = ["--instance", str(instance_root)]
    assert cli_entrypoint.main([*prefix, "settings", "set", "--seed", "731"]) == 0
    capsys.readouterr()
    monkeypatch.setenv("CLI_TEST_API_KEY", "disposable-test-key")
    lock = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=InstanceLockHolder(
            pid=os.getpid(), started_at=time(), runtime_id="test-writer"
        ),
    )
    lock.acquire()
    try:
        code = cli_entrypoint.main([*prefix, *command])
    finally:
        lock.release()
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    error = json.loads(captured.err.splitlines()[-1])
    assert error["error"] == "INSTANCE_IN_USE"
    assert "Stop" in error["message"]
    assert "--connect" in error["message"]


def test_start_reaches_capability_owner_without_optional_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts: list[dict[str, object]] = []
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    real_which = cli.shutil.which
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: None if name == "bwrap" else real_which(name)
    )
    monkeypatch.setattr(startup, "attach_to_running_host", lambda **_options: None)
    monkeypatch.setattr(
        startup,
        "start_cli_application_host",
        lambda **options: starts.append(options) or 0,
    )
    code = cli_entrypoint.main(
        ["--instance", str(tmp_path / "instance"), "start", "--no-open"]
    )
    assert code == 0
    assert len(starts) == 1
