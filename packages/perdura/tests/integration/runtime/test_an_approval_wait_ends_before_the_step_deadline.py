"""An approval wait never keeps the Agent from sleeping.

A call that needs approval waits inside its Step. A decision inside the Step's
compute budget continues that same call. A later one finds the Step already
ended as waiting for approval, the Context asleep and the card pending; the
answer wakes the Agent, and the call that asked did not run.
"""

import tempfile
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path

import anyio
import pytest
import yaml
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_completion,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.abi.execution.syscall import (
    AUTHORIZATION_WAIT_DEFERRED,
    OperationOutcome,
    OperationPhase,
)
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepTerminalKind
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

# The syscall reserve before this deadline ends the wait; the rest is the budget a
# prompt decision has.
_COMPUTE_DEADLINE_SECONDS = 9.0
_STOP_GRACE_SECONDS = 5.0


@pytest.fixture
def host_files() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="perdura-approval-wait-",
        # Host files must not live in the Task's private IPC or /tmp views.
        dir="/var/tmp",
    ) as directory:
        yield Path(directory).resolve()


class _HoldContinuation(QueuedInferenceServer):
    """Serve the first turn, then hold every later one until released."""

    def __init__(self, responses: Sequence[ScriptedTurn]) -> None:
        super().__init__(responses)
        self.continuation_requested = threading.Event()
        self.release_continuation = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        if self.request_count > 1:
            self.continuation_requested.set()
            if not self.release_continuation.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("the continuation turn was not released")
        return super()._select_response()


def _configure(instance: Path) -> None:
    instance.mkdir(parents=True, exist_ok=True)
    instance_config_path(instance).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": _COMPUTE_DEADLINE_SECONDS,
                        "compute_stop_grace_seconds": _STOP_GRACE_SECONDS,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def _cards(state: ContextState):
    return [
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
    ]


def _file_operations(state: ContextState):
    return [
        operation
        for operation in state.operations.operations
        if operation.request.name == "file.python_io"
    ]


async def _answer(host, context_id, card, decision) -> None:
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


def _program(destination: Path) -> str:
    return (
        f"from pathlib import Path\nPath({str(destination)!r}).mkdir()\nreturn 'made'"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent makes one directory in a temporary external folder and launches no commands.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("decision", ("approve", "always", "deny"))
async def test_a_late_decision_wakes_an_agent_whose_step_ended_waiting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
    decision: str,
) -> None:
    instance = tmp_path / "instance"
    _configure(instance)
    destination = host_files / "output" / "made"
    destination.parent.mkdir()
    program = _program(destination)
    inference = _HoldContinuation(
        (
            execute_python_turn("Make the directory outside the roots.", program),
            execute_python_turn(
                "Make it again after the decision.",
                program if decision != "deny" else "return 'denied'",
            ),
        )
    )
    with inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Make an approved directory after a late decision",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey(f"late-{decision}"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            asleep = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the Step to end waiting for its approval",
            )
            [card] = _cards(asleep)
            [step] = asleep.steps
            assert step.terminal is not None
            assert step.terminal.kind is StepTerminalKind.COMPLETED
            assert step.terminal.error is None
            wait_reason = asleep.runs[-1].wait_reason
            assert wait_reason is not None
            assert wait_reason.kind is RunWaitReasonKind.APPROVAL_PENDING
            [operation] = _file_operations(asleep)
            assert operation.phase is OperationPhase.SETTLED
            assert operation.outcome is OperationOutcome.CANCELLED
            assert operation.error is not None
            assert operation.error.code == AUTHORIZATION_WAIT_DEFERRED
            assert not destination.exists()
            # The Context sleeps: no continuation is asked of the model.
            await anyio.sleep(1.0)
            assert not inference.continuation_requested.is_set()

            await _answer(host, context_id, card, decision)
            woken = await anyio.to_thread.run_sync(
                inference.continuation_requested.wait, 60
            )
            assert woken, "the answer did not wake the sleeping Context"
            inference.release_continuation.set()
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING,
                what="the woken Agent to finish",
            )
            result = await wait_for_store_completion(
                host.store_root, ContextId(context_id)
            )
            assert isinstance(result, Success), result
            assert len(_cards(final)) == 1
            assert len(final.steps) == 2
            second = final.steps[1]
            assert second.terminal is not None
            assert second.terminal.kind is StepTerminalKind.COMPLETED
            if decision == "deny":
                assert result.unwrap().output == "denied"
                assert not destination.exists()
            else:
                assert result.unwrap().output == "made"
                assert destination.is_dir()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent makes one directory in a temporary external folder and launches no commands.",
)
@pytest.mark.anyio
async def test_a_prompt_decision_continues_the_original_call_in_its_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_files: Path,
) -> None:
    instance = tmp_path / "instance"
    _configure(instance)
    destination = host_files / "output" / "made"
    destination.parent.mkdir()
    inference = _HoldContinuation(
        (execute_python_turn("Make the directory.", _program(destination)),)
    )
    with inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        async with open_lane_host(instance) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Make an approved directory promptly",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("prompt-approval"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            pending = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(_cards(state)),
                what="the directory call awaiting its approval",
            )
            [card] = _cards(pending)
            [blocked] = pending.steps
            assert blocked.terminal is None
            await _answer(host, context_id, card, "approve")
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING,
                what="the original call to finish after approval",
            )
            result = await wait_for_store_completion(
                host.store_root, ContextId(context_id)
            )
            assert isinstance(result, Success), result
            assert result.unwrap().output == "made"
            [only] = final.steps
            assert only.step_id == blocked.step_id
            assert only.terminal is not None
            assert only.terminal.kind is StepTerminalKind.COMPLETED
            [operation] = _file_operations(final)
            assert operation.outcome is OperationOutcome.SUCCEEDED
            assert destination.is_dir()
            assert not inference.continuation_requested.is_set()
