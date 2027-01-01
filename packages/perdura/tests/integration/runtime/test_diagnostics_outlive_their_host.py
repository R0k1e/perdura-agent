"""A Host keeps its diagnostics in bounded log files that later readers see.

A real Host records a provider retry and a failed Context residency. The retry
counts down on the progress read. The failure asks for attention while the Host
run that had it lasts, and `perdura observe` reads its record beside the next
Host and once no Host runs. The database an earlier release left in the Instance
root is never touched.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import pytest
from anyio import to_thread
from anyio.abc import TaskGroup
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura import __main__ as cli_entrypoint
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.telemetry.runtime_diagnostics import (
    resolve_runtime_diagnostic_file_path,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_RESIDENCY = RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED.value
_EARLIER_DATABASE = b"left by an earlier release"
_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)


async def _residency_failures(
    http: httpx.AsyncClient, context_id: str
) -> list[dict[str, object]]:
    response = await http.get("/ui-api/v1/diagnostics/attention")
    assert response.status_code == 200, response.text
    return [
        group
        for group in response.json()
        if group["subject"] == _RESIDENCY and group["context_id"] == context_id
    ]


async def _recorded_codes(
    root: Path, context_id: str, capsys: pytest.CaptureFixture[str]
) -> set[str]:
    """The diagnostics of the Context that `perdura observe` lists."""

    capsys.readouterr()
    exit_code = await to_thread.run_sync(
        cli_entrypoint.main,
        ["--instance", str(root), "observe", "diagnostics", "--context-id", context_id],
    )
    assert exit_code == 0
    return {record["code"] for record in json.loads(capsys.readouterr().out)}


async def test_diagnostics_are_read_live_after_a_restart_and_without_a_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_reconcile = EventSourceBindingRuntime.reconcile
    original_start = EventSourceBindingRuntime.start
    failing: set[ContextId] = set()
    held: set[ContextId] = set()
    bound: dict[ContextId, anyio.Event] = {}

    async def fail_once(self: EventSourceBindingRuntime, context_id: ContextId) -> None:
        if context_id in failing:
            failing.discard(context_id)
            raise ValueError("injected Context observer failure")
        await original_reconcile(self, context_id)

    async def hold_open(
        self: EventSourceBindingRuntime, context_id: ContextId, task_group: TaskGroup
    ) -> None:
        if context_id in held:
            await anyio.sleep_forever()
        await original_start(self, context_id, task_group)
        bound.setdefault(context_id, anyio.Event()).set()

    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", fail_once)
    monkeypatch.setattr(EventSourceBindingRuntime, "start", hold_open)
    recorded = {_RESIDENCY, RuntimeDiagnosticCode.INFERENCE_RETRY.value}
    root = tmp_path / "instance"
    root.mkdir()
    earlier = root / "runtime-diagnostics.db"
    earlier.write_bytes(_EARLIER_DATABASE)
    park = execute_python_turn("Wait.", PARK_PROGRAM)
    async with scripted_inference(root, monkeypatch, (_OVERLOADED, park, park)):
        await set_instance_settings(
            root,
            (
                "--retry",
                json.dumps({"max_attempts": 3, "wait_min": 3.0, "wait_max": 3.0}),
            ),
        )
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Wait to be told.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("create-outlive"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    progress = (
                        await host.http.get(
                            f"/ui-api/v1/contexts/{context_id}/progress"
                        )
                    ).json()
                    if progress.get("provider_retry") is not None:
                        break
                    await anyio.sleep(0.05)
            assert progress["provider_retry"]["attempts"] == 1
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=parked,
                what="the retried inference to run its code and park",
            )
            await bound.setdefault(ContextId(context_id), anyio.Event()).wait()

            failing.add(ContextId(context_id))
            held.add(ContextId(context_id))
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{context_id}",
                headers={"Idempotency-Key": "change:outlive"},
                json={"expected_revision": state.record.revision, "title": "fails"},
            )
            assert changed.status_code == 200, changed.text
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not await _residency_failures(host.http, context_id):
                    await anyio.sleep(0.05)

        async with open_lane_host(root) as next_host:
            # This Host had no such failure, so nobody has to handle it now.
            assert await _residency_failures(next_host.http, context_id) == []
            assert recorded <= await _recorded_codes(root, context_id, capsys)

    capsys.readouterr()
    exit_code = await to_thread.run_sync(
        cli_entrypoint.main,
        ["--instance", str(root), "observe", "context", "--context-id", context_id],
    )
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["warning_count"] >= 1
    assert resolve_runtime_diagnostic_file_path(root).is_file()
    assert earlier.read_bytes() == _EARLIER_DATABASE
    assert sorted(path.name for path in root.glob("runtime-diagnostics.db*")) == [
        earlier.name
    ]
    # The recorded faults are listed without a Host, the Context-level one too.
    assert recorded <= await _recorded_codes(root, context_id, capsys)
