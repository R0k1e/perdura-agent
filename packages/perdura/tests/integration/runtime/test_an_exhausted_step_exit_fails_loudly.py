"""A refused Step exit fails its Run; recovery admits an ordinary new Run.

One Host under one kernel-recovery overlay: its Context Run loop first refuses
every completed Step exit, which fails a root Run; then none, and a fresh Run
succeeds.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import httpx
import pytest
import yaml
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.api.http.deps import HostServerState
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.run.definitions import RECORD_STEP_EXIT as RUN_RECORD_STEP_EXIT
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import RunId as RuntimeRunId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("an-exhausted-step-exit-fails-loudly"),
]

_OBSERVATION_KEY = "an-exhausted-step-exit-fails-loudly"

# Dispatch offers an exit once and retries it this many times.
_KERNEL_RECOVERY_ATTEMPTS = 2
_EXIT_OFFERS = _KERNEL_RECOVERY_ATTEMPTS + 1

_REFUSAL_MARKER = "exit-refused-by-the-scenario-7c41"

# KEEP: the refused Run consumes this turn.
_CONTINUING_STEP = execute_python_turn(
    "Recording progress before the Run refuses to settle.",
    '''progress_marker = "this Step's exit is refused"''',
)

# KEEP: the fresh Run consumes this following scripted turn.
_RETURNING_STEP = execute_python_turn(
    "Returning once the attempt was replaced.",
    """return {"restarted": True}""",
)

# The refused root Run, then the fresh Run.
_TURNS = (_CONTINUING_STEP, _RETURNING_STEP)


class _InjectedExitRefusal(RuntimeError):
    """What the Context Run loop raises for a refused Step exit in this file."""


class _Refusing(Enum):
    EVERY_COMPLETED_EXIT = "every completed exit"
    NOTHING = "nothing"


class _RefusedStepExit:
    """Track injected refusals while a Run Step exit is retried."""

    def __init__(self) -> None:
        self.refusing = _Refusing.EVERY_COMPLETED_EXIT
        self.offers: dict[_Refusing, int] = dict.fromkeys(_Refusing, 0)


def _write_runtime_overlay(store_root: Path) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "max_kernel_recovery_attempts": _KERNEL_RECOVERY_ATTEMPTS,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


@dataclass(frozen=True)
class _OpenHost:
    client: Client
    state: HostServerState
    store_root: Path


@asynccontextmanager
async def _open_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
) -> AsyncIterator[_OpenHost]:
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_runtime_overlay(store_root)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                yield _OpenHost(
                    client=client,
                    state=host_server_state(app),
                    store_root=store_root,
                )


async def _create_context(host: _OpenHost, task: str) -> tuple[str, str, str]:
    started = await host.client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(started, Success), started
    receipt = started.unwrap()
    snapshot = await wait_for_context_state(
        host.state,
        context_id=receipt.context_id,
        predicate=lambda current: bool(current.runs),
        what="the initial execution admission",
    )
    return (
        receipt.context_id,
        receipt.channel_id,
        str(snapshot.runs[0].invocation.run_id),
    )


async def _await_run_phase(
    host: _OpenHost,
    context_id: str,
    run_id: str,
    phase: RunPhase,
) -> None:
    try:
        await wait_for_run_phase(
            host.state,
            context_id=context_id,
            run_id=run_id,
            phase=phase,
        )
    except AssertionError as error:
        snapshot = await host.state.services.runtime.snapshot(
            RuntimeContextId(context_id)
        )
        run = snapshot.run(RuntimeRunId(run_id))
        terminal_step_errors = tuple(
            {
                "step_id": str(step.step_id),
                "error": (
                    None
                    if step.terminal is None or step.terminal.error is None
                    else step.terminal.error.developer.summary
                ),
            }
            for step in snapshot.steps_of(RuntimeRunId(run_id))
            if step.terminal is not None and step.terminal.error is not None
        )
        raise AssertionError(
            f"{error}; run_error={None if run.error is None else run.error.developer.summary!r}; "
            f"terminal_step_errors={terminal_step_errors!r}; "
            f"run_phase={run.phase.value}"
        ) from error


def _outcome_json(outcome: RunOutcome) -> JsonObject:
    return {
        "status": outcome.status.value,
        "output": outcome.output,
        "error": outcome.error,
        "failure_origin": None
        if outcome.failure_origin is None
        else outcome.failure_origin.value,
    }


async def _result(host: _OpenHost, context_id: str) -> RunOutcome:
    result = await wait_for_store_completion(host.store_root, ContextId(context_id))
    assert isinstance(result, Success), result
    return result.unwrap()


def _refusing_exits(monkeypatch: pytest.MonkeyPatch, refusal: _RefusedStepExit) -> None:
    submit = ContextSupervisor.submit

    async def refuse_exit(
        supervisor: ContextSupervisor,
        context_id: RuntimeContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == RUN_RECORD_STEP_EXIT:
            state = await supervisor.snapshot(context_id)
            run = state.run(command.data.run_id)
            refused = (
                command.data.terminal.kind is StepTerminalKind.COMPLETED
                and refusal.refusing is _Refusing.EVERY_COMPLETED_EXIT
            )
            if refused:
                refusal.offers[refusal.refusing] += 1
                raise _InjectedExitRefusal(
                    f"{_REFUSAL_MARKER}; context_id={context_id!r} "
                    f"run_id={run.invocation.run_id!r}"
                )
        return await submit(supervisor, context_id, command, deadline=deadline)

    monkeypatch.setattr(ContextSupervisor, "submit", refuse_exit)


async def _refused_root_run(
    host: _OpenHost, store_root: Path, refusal: _RefusedStepExit
) -> JsonObject:
    context_id, _, failed_run_id = await _create_context(
        host, "settle a Step whose terminal record is refused"
    )
    await _await_run_phase(host, context_id, failed_run_id, RunPhase.FAILED)
    failed_state = host.state.services.runtime.resident_state(
        RuntimeContextId(context_id)
    )
    failed_run = failed_state.run(RuntimeRunId(failed_run_id))
    failed_steps_state = failed_state.steps_of(RuntimeRunId(failed_run_id))
    failed_steps = await read_test_context_steps(store_root, context_id)
    return {
        "offers_at_failure": refusal.offers[_Refusing.EVERY_COMPLETED_EXIT],
        "run_id": failed_run_id,
        "phase": failed_run.phase.value,
        "error_summary": None
        if failed_run.error is None
        else failed_run.error.developer.summary,
        "result": _outcome_json(await _result(host, context_id)),
        "step_terminal_error_summaries": [
            None
            if step.terminal is None or step.terminal.error is None
            else step.terminal.error.developer.summary
            for step in failed_steps_state
        ],
        "recorded_step_errors": [step.error for step in failed_steps],
    }


async def _refused_exits(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    refusal = _RefusedStepExit()
    _refusing_exits(monkeypatch, refusal)
    async with _open_host(store_root, monkeypatch, _TURNS) as host:
        observation: JsonObject = {
            "root": await _refused_root_run(host, store_root, refusal)
        }
        refusal.refusing = _Refusing.NOTHING
        recovery_context_id, _, recovery_run_id = await _create_context(
            host, "start a fresh Run after the prior Run failed"
        )
        await _await_run_phase(
            host, recovery_context_id, recovery_run_id, RunPhase.SUCCEEDED
        )
        observation["recovery"] = {
            "run_id": recovery_run_id,
            "result": _outcome_json(await _result(host, recovery_context_id)),
        }
    return observation


async def _scenario(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _refused_exits(attempt_root, monkeypatch),
    )
    scenario = observation[name]
    assert isinstance(scenario, dict), name
    return scenario


@pytest.mark.anyio
async def test_a_refused_step_exit_fails_its_run_and_recovery_starts_a_new_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused Step exit fails its Run; recovery starts an ordinary new Run."""

    failed = await _scenario(module_temp_root, monkeypatch, "root")
    recovery = await _scenario(module_temp_root, monkeypatch, "recovery")

    assert failed["offers_at_failure"] == _EXIT_OFFERS
    assert failed["phase"] == RunPhase.FAILED.value
    summary = failed["error_summary"]
    assert isinstance(summary, str)
    assert _REFUSAL_MARKER in summary
    assert _InjectedExitRefusal.__name__ in summary
    failed_result = failed["result"]
    assert isinstance(failed_result, dict)
    assert failed_result["status"] == RunOutcomeStatus.FAILED.value, failed_result
    assert (
        failed_result["failure_origin"] == RunFailureClaimOrigin.SYSTEM_TERMINAL.value
    ), failed_result
    assert _REFUSAL_MARKER in str(failed_result["error"])
    assert failed["step_terminal_error_summaries"] == [summary]
    recorded_step_errors = failed["recorded_step_errors"]
    assert isinstance(recorded_step_errors, list)
    assert len(recorded_step_errors) == 1, recorded_step_errors
    assert isinstance(recorded_step_errors[0], str)
    assert _REFUSAL_MARKER in recorded_step_errors[0]

    recovered = recovery["result"]
    assert isinstance(recovered, dict)
    assert recovered["status"] == RunOutcomeStatus.RETURNED.value, recovered
    assert recovered["output"] == {"restarted": True}
    assert recovery["run_id"] != failed["run_id"]
