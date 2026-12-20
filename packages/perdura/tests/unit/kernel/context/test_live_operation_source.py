"""A call may ask and act only while the source its own origin names is live.

A Step proves it with its Run, a CodeRun with its claim. Each condition is
broken alone, for both origins where both have it.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.live_code_run import CODE_CLAIM, CODE_RUN, code_call, with_operation
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallName,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunOperationSummary,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    operation_source,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.authorization import authorization_wait_resumable
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
)

pytestmark = pytest.mark.contract_family("permission.admission")

_CALL = OperationId("call")
_ORIGINS = ("step", "code")


def _state(tmp_path: Path, origin: str) -> ContextState:
    boundary = NativeRunOperationBoundary(tmp_path)
    if origin == "code":
        code_call(boundary, "communication.channel.send", operation_id=_CALL)
    else:
        boundary.executor("communication.channel.send", {}, operation_id=_CALL)
    return boundary.state


def _record(**change: object) -> Callable[[ContextState], ContextState]:
    return lambda state: state.model_copy(
        update={"record": state.record.model_copy(update=change)}
    )


def _call(**change: object) -> Callable[[ContextState], ContextState]:
    return lambda state: with_operation(
        state, state.operations.require(_CALL).model_copy(update=change)
    )


def _code(**change: object) -> Callable[[ContextState], ContextState]:
    return lambda state: state.model_copy(
        update={"code_runs": state.code_runs.model_copy(update=change)}
    )


def _cancel_requested(state: ContextState) -> ContextState:
    submission = state.code_runs.submission(CODE_RUN)
    assert submission is not None
    return _code(pending=(submission.model_copy(update={"cancel_reason": "Stop it"}),))(
        state
    )


def _not_interactive(state: ContextState) -> ContextState:
    run = state.runs[-1]
    configuration = run.configuration
    return state.with_execution(
        run.model_copy(
            update={
                "configuration": configuration.model_copy(
                    update={
                        "settings": configuration.settings.model_copy(
                            update={
                                "interaction_mode": RunInteractionMode.NON_INTERACTIVE
                            }
                        )
                    }
                )
            }
        )
    )


def _is_live(
    state: ContextState, *, goal_epoch: int, require_interactive: bool = True
) -> bool:
    try:
        validate_live_operation_permission_origin(
            operation_source(
                state, state.operations.require(_CALL), goal_epoch=goal_epoch
            ),
            state,
            require_interactive=require_interactive,
        )
    except ContextCommandRefused:
        return False
    return True


@pytest.mark.parametrize("origin", _ORIGINS)
def test_a_running_source_can_ask(tmp_path: Path, origin: str) -> None:
    state = _state(tmp_path, origin)
    assert _is_live(state, goal_epoch=state.record.permission_goal_epoch)


@pytest.mark.parametrize("origin", _ORIGINS)
@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_record(lifecycle=ContextLifecycle.CLOSED), id="closed"),
        pytest.param(_record(opened_message_id=None), id="not-opened"),
        pytest.param(_record(paused=True), id="paused"),
        pytest.param(_record(permission_goal_epoch=7), id="another-goal"),
        pytest.param(
            _call(
                phase=OperationPhase.SETTLED,
                outcome=OperationOutcome.CANCELLED,
                terminal_at=OccurredAt(11),
            ),
            id="settled",
        ),
        pytest.param(_call(context_id=ContextId("another")), id="another-context"),
    ],
)
def test_a_shared_condition_refuses_both_origins(
    tmp_path: Path, origin: str, broken: Callable[[ContextState], ContextState]
) -> None:
    state = _state(tmp_path, origin)
    epoch = state.record.permission_goal_epoch
    assert not _is_live(broken(state), goal_epoch=epoch)


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_code(running=()), id="not-running"),
        pytest.param(_code(goal_revision=CodeGoalRevision(value=1)), id="revised"),
        pytest.param(_cancel_requested, id="cancel-requested"),
        pytest.param(
            _call(origin=CodeRunOperationOrigin(claim_message_id=MessageId("another"))),
            id="another-claim",
        ),
    ],
)
def test_code_proves_itself_with_its_current_claim(
    tmp_path: Path, broken: Callable[[ContextState], ContextState]
) -> None:
    state = _state(tmp_path, "code")
    epoch = state.record.permission_goal_epoch
    assert not _is_live(broken(state), goal_epoch=epoch)


@pytest.mark.parametrize("origin", _ORIGINS)
def test_a_request_that_forbids_questions_only_stops_the_asking(
    tmp_path: Path, origin: str
) -> None:
    state = _not_interactive(_state(tmp_path, origin))
    epoch = state.record.permission_goal_epoch
    assert not _is_live(state, goal_epoch=epoch)
    assert _is_live(state, goal_epoch=epoch, require_interactive=False)


@pytest.mark.parametrize(
    ("phase", "handle", "live"),
    [
        (OperationPhase.EXECUTING, True, True),
        (OperationPhase.REQUEST_COMMITTED, True, False),
        (OperationPhase.EXECUTING, False, False),
    ],
)
def test_only_the_work_of_a_handle_outlives_its_code(
    tmp_path: Path, phase: OperationPhase, handle: bool, live: bool
) -> None:
    state = _state(tmp_path, "code")
    state = _call(
        phase=phase,
        host_handle_source_operation_id=OperationId("started-by") if handle else None,
    )(_code(running=())(state))
    epoch = state.record.permission_goal_epoch
    assert _is_live(state, goal_epoch=epoch) is live


def _summary(
    name: str, certainty: OperationOutcomeCertainty
) -> CodeRunOperationSummary:
    return CodeRunOperationSummary(
        operation_id=OperationId("beside"),
        name=SyscallName(name),
        outcome=None,
        certainty=certainty,
    )


def _after_its_code(
    state: ContextState,
    outcome: CodeRunOutcome = CodeRunOutcome.CANCELLED,
    *beside: CodeRunOperationSummary,
) -> ContextState:
    """The same call, waiting for an approval, once its code has settled."""

    (claim,) = state.code_runs.running
    state = _code(
        running=(),
        pending=(),
        settled=(CodeRunSettlement(claim=claim, outcome=outcome, operations=beside),),
    )(state)
    return _call(
        phase=OperationPhase.REQUEST_COMMITTED,
        authorization=OperationAuthorization(
            state=OperationAuthorizationState.AWAITING,
            goal_epoch=state.record.permission_goal_epoch,
            request_message_ids=(MessageId("card"),),
        ),
    )(state)


def _continues(state: ContextState) -> bool:
    return authorization_wait_resumable(state, state.operations.require(_CALL))


@pytest.mark.parametrize(
    "outcome",
    [
        CodeRunOutcome.SUCCEEDED,
        CodeRunOutcome.FAILED,
        CodeRunOutcome.CANCELLED,
        CodeRunOutcome.INTERRUPTED,
    ],
)
def test_a_waiting_call_outlives_its_code_but_asks_no_more(
    tmp_path: Path, outcome: CodeRunOutcome
) -> None:
    state = _after_its_code(_state(tmp_path, "code"), outcome)
    epoch = state.record.permission_goal_epoch
    assert _continues(state)
    assert _is_live(state, goal_epoch=epoch, require_interactive=False)
    assert not _is_live(state, goal_epoch=epoch)


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_record(lifecycle=ContextLifecycle.CLOSING), id="closing"),
        pytest.param(_record(paused=True), id="paused"),
        pytest.param(_record(permission_goal_epoch=7), id="another-goal"),
        pytest.param(
            _record(
                control_action=ContextControlAction.CANCEL,
                control_occurred_at=OccurredAt(10_000_000_000),
            ),
            id="cancelled",
        ),
        pytest.param(_code(goal_revision=CodeGoalRevision(value=1)), id="revised"),
        pytest.param(_code(settled=()), id="unknown-code"),
        pytest.param(_call(authorization=None), id="never-asked"),
    ],
)
def test_a_stopped_context_ends_the_call_its_code_left(
    tmp_path: Path, broken: Callable[[ContextState], ContextState]
) -> None:
    state = _after_its_code(_state(tmp_path, "code"))
    assert _continues(state)
    assert not _continues(broken(state))


@pytest.mark.parametrize(
    ("outcome", "name", "certainty", "continues"),
    [
        (
            CodeRunOutcome.INTERRUPTED,
            "web.fetch",
            OperationOutcomeCertainty.MAY_HAVE_RUN,
            False,
        ),
        (
            CodeRunOutcome.INTERRUPTED,
            "web.fetch",
            OperationOutcomeCertainty.NOT_STARTED,
            True,
        ),
        (
            CodeRunOutcome.INTERRUPTED,
            min(WAIT_ONLY_SYSCALLS),
            OperationOutcomeCertainty.MAY_HAVE_RUN,
            True,
        ),
        (
            CodeRunOutcome.FAILED,
            "web.fetch",
            OperationOutcomeCertainty.MAY_HAVE_RUN,
            True,
        ),
    ],
    ids=["unknown-effect", "unstarted-effect", "only-a-wait", "not-interrupted"],
)
def test_an_unknown_effect_of_interrupted_code_ends_its_other_calls(
    tmp_path: Path,
    outcome: CodeRunOutcome,
    name: str,
    certainty: OperationOutcomeCertainty,
    continues: bool,
) -> None:
    state = _after_its_code(
        _state(tmp_path, "code"), outcome, _summary(name, certainty)
    )
    assert _continues(state) is continues


def test_an_origin_without_an_execution_cannot_be_asked(tmp_path: Path) -> None:
    state = _state(tmp_path, "code")
    context_id = state.record.context_id
    state = _call(
        origin=AppPortOperationOrigin(
            context_id=context_id,
            declaring_context_id=context_id,
            name=PluginName("app"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("0" * 64),
            activation_message_id=CODE_CLAIM,
            port_name="port",
            call_id=RequestId("request"),
        )
    )(state)
    assert not _is_live(state, goal_epoch=state.record.permission_goal_epoch)
