"""A Host shutdown settles each started Run Step or leaves recovery evidence.

These scenarios cross the public Run API, real sandbox, Host lifespan, and the
native Context MessageLog. Test-only release markers live in the Context workspace
(`context_workspace_root`); Agent-written start and completion markers live in the
Run private directory. No Job or Task storage path is part of the observation.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import pytest
import yaml
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_MARKER_ROOT = ".perdura"
_START_MARKER = "step_python_started.marker"
_COMPLETION_MARKER = "step_python_completed.marker"
_RELEASE_MARKER = "step_released.marker"
_LONG_OPERATION_TIMEOUT_SECONDS = 600.0
_SETTLEMENT_TIMEOUT_SECONDS = 5.0


def _step_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Compute until the Host shutdown releases this Step.",
        f"""from pathlib import Path

private_markers = Path(me.agentdir) / {_MARKER_ROOT!r}
private_markers.mkdir(parents=True, exist_ok=True)
(private_markers / {_START_MARKER!r}).write_text("started", encoding="utf-8")
released = Path(me.workspace) / {_MARKER_ROOT!r} / {_RELEASE_MARKER!r}
spins = 0
while not released.exists():
    spins += 1
(private_markers / {_COMPLETION_MARKER!r}).write_text("completed", encoding="utf-8")
await suspend()""",
    )


def _write_runtime_overlay(
    store_root: Path,
    *,
    operation_timeout_seconds: float,
    settlement_timeout_seconds: float,
) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": operation_timeout_seconds,
                        "decision_phase_timeout_seconds": operation_timeout_seconds,
                        "step_settlement_timeout_seconds": settlement_timeout_seconds,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _context_request() -> ContextCreateRequest:
    return ContextCreateRequest(
        goal="settle one started Step during Host shutdown",
        spec=ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=(),
        ),
    )


async def _create_context(client: Client, key: str):
    result = await client.contexts.create(
        _context_request(), idempotency_key=IdempotencyKey(key)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


async def _wait_for_marker(path: Path, *, what: str) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.is_file():
            await anyio.sleep(0.05)
    assert path.is_file(), f"{what} was not written: {path}"


def _release_step(workspace: Path) -> None:
    marker = workspace / _MARKER_ROOT / _RELEASE_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("released", encoding="utf-8")


async def _release_after_shutdown(workspace: Path, shutdown: ShutdownClock) -> None:
    await shutdown.provider_stop.wait()
    _release_step(workspace)


def _raw_context_messages(
    store_root: Path, context_id: ContextId
) -> tuple[tuple[str, dict[str, object]], ...]:
    path = context_store_path(store_root, context_id)
    with sqlite_transaction(path) as connection:
        rows = connection.execute(
            "SELECT name, data_json FROM message_log ORDER BY seq"
        ).fetchall()
    return tuple(
        (str(name), json.loads(decode_payload_bytes(data_json)))
        for name, data_json in rows
    )


def _step_exit_records(
    messages: tuple[tuple[str, dict[str, object]], ...],
    *,
    run_id: RunId,
    step_id: StepId,
) -> tuple[dict[str, object], ...]:
    return tuple(
        data
        for name, data in messages
        if name == str(STEP_EXIT_RECORDED)
        and data.get("run_id") == str(run_id)
        and data.get("step_id") == str(step_id)
    )


async def _started_step(
    state: object,
    *,
    context_id: ContextId,
    run_id: RunId,
) -> StepId:
    snapshot = await wait_for_context_state(
        state,
        context_id=str(context_id),
        predicate=lambda current: current.active_step(run_id) is not None,
        what="the Run to admit its first Step",
        run_id=run_id,
    )
    active = snapshot.active_step(run_id)
    assert active is not None
    return active.step_id


async def _shutdown_with_released_step(
    *,
    store_root: Path,
    key: str,
) -> tuple[ContextId, RunId, StepId, Path]:
    shutdown = ShutdownClock()
    async with anyio.create_task_group() as release:
        app = create_test_http_app(store_root, shutdown_clock=shutdown)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started = await _create_context(client, key)
                context_id = ContextId(started.context_id)
                admitted = await wait_for_context_state(
                    host,
                    context_id=str(context_id),
                    predicate=lambda current: bool(current.runs),
                    what="the initial Context execution",
                )
                run_id = admitted.runs[0].invocation.run_id
                step_id = await _started_step(
                    host, context_id=context_id, run_id=run_id
                )
                private = context_shared_root(store_root, context_id)
                workspace = context_workspace_root(store_root, context_id)
                await _wait_for_marker(
                    private / _MARKER_ROOT / _START_MARKER,
                    what="the Step's first Python statement",
                )
                release.start_soon(_release_after_shutdown, workspace, shutdown)
    return context_id, run_id, step_id, private


@pytest.mark.anyio
async def test_clean_shutdown_commits_a_started_step_before_the_context_log_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "clean-shutdown-step-settlement"
    _write_runtime_overlay(
        store_root,
        operation_timeout_seconds=_LONG_OPERATION_TIMEOUT_SECONDS,
        settlement_timeout_seconds=_SETTLEMENT_TIMEOUT_SECONDS,
    )
    async with scripted_inference(store_root, monkeypatch, (_step_program(),)):
        (
            context_id,
            run_id,
            step_id,
            private,
        ) = await _shutdown_with_released_step(
            store_root=store_root,
            key="run:clean-shutdown-step-settlement",
        )

        messages_after_shutdown = _raw_context_messages(store_root, context_id)
        exits = _step_exit_records(
            messages_after_shutdown, run_id=run_id, step_id=step_id
        )
        assert len(exits) == 1, messages_after_shutdown
        assert exits[0]["terminal"]["kind"] == "completed", exits[0]
        assert (private / _MARKER_ROOT / _COMPLETION_MARKER).read_text(
            encoding="utf-8"
        ) == "completed"

        restarted = create_test_http_app(store_root)
        async with restarted.router.lifespan_context(restarted):
            host = host_server_state(restarted)
            snapshot = await host.services.runtime.snapshot(context_id)
            assert snapshot.run(run_id).phase is RunPhase.WAITING

        after_restart = _raw_context_messages(store_root, context_id)
        assert (
            _step_exit_records(after_restart, run_id=run_id, step_id=step_id) == exits
        )


@pytest.mark.anyio
async def test_clean_shutdown_settles_within_the_operation_and_settlement_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "clean-shutdown-budget"
    _write_runtime_overlay(
        store_root,
        operation_timeout_seconds=_LONG_OPERATION_TIMEOUT_SECONDS,
        settlement_timeout_seconds=_SETTLEMENT_TIMEOUT_SECONDS,
    )
    async with scripted_inference(store_root, monkeypatch, (_step_program(),)):
        (
            context_id,
            run_id,
            step_id,
            _private,
        ) = await _shutdown_with_released_step(
            store_root=store_root,
            key="run:clean-shutdown-budget",
        )

    messages = _raw_context_messages(store_root, context_id)
    exits = _step_exit_records(messages, run_id=run_id, step_id=step_id)
    assert len(exits) == 1, messages
    assert exits[0]["terminal"]["kind"] == "completed", exits[0]


@pytest.mark.anyio
async def test_a_python_error_during_shutdown_keeps_the_ledger_and_its_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    work = execute_python_turn(
        "Check the ledger.",
        f"""from pathlib import Path
balance = 42
markers = Path(me.agentdir) / {_MARKER_ROOT!r}
markers.mkdir(parents=True, exist_ok=True)
with (markers / {_START_MARKER!r}).open("a") as ledger:
    ledger.write(str(balance))
released = Path(me.workspace) / {_MARKER_ROOT!r} / {_RELEASE_MARKER!r}
while not released.exists():
    pass
raise ValueError('ledger does not balance')""",
    )
    read = execute_python_turn(
        "Inspect the balance.",
        "from pathlib import Path\n"
        'saved = (Path(me.agentdir) / "result").write_text(str(globals().get("balance")))\n'
        "return True",
    )
    async with scripted_inference(root, monkeypatch, (work, read)) as provider:
        context, run, step, private = await _shutdown_with_released_step(
            store_root=root, key="ledger"
        )
        async with open_lane_host(root) as host:
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES
                and not awaits_system_recovery(state.runs[-1]),
                what="the ledger check to finish",
            )
        assert (private / _MARKER_ROOT / _START_MARKER).read_text() == "42"
        assert (private / "result").read_text() == "42"
        assert state.run(run).phase is RunPhase.SUCCEEDED
        terminal = state.step(step).terminal
        assert terminal is not None and terminal.error is not None
        assert terminal.namespace_manifest_sha256 is not None
        assert "ledger does not balance" in terminal.error.developer.summary
        assert "ledger does not balance" in json.dumps(provider.received_payloads[1])


pytestmark = pytest.mark.contract_family("runtime.execution")
