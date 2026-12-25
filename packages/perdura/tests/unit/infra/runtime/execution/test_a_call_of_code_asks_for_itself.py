"""A call of code asks, waits and expires on the proof of its own CodeRun.

The same executor serves a Step's call; the kernel refuses a card that no
live origin proves.
"""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from helpers.communication_state import with_messages
from helpers.inbox_entries import inbox_entry
from helpers.live_code_run import (
    CODE_CLAIM,
    CODE_RUN,
    code_executor,
    with_operation,
)
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    DeveloperDiagnostic,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
)
from perdura.abi.execution.syscall_wait import bind_code_end
from perdura.abi.notice.message import Message
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
    allowed_once_for_code_call,
    approval_still_applies,
    cards_of_one_code_call,
    code_waits_on_card,
    covered_by_a_standing_grant,
    decide_admit_permission_approval,
    unspent_approval,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.conversation_projection import settle_awaited_inputs
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.workspace_grants import inherited_workspace_grants
from perdura.kernel.inbox.models import InboxState
from perdura.kernel.syscall.interrupted_operation_recovery import (
    settle_interrupted_operation,
)
from perdura.kernel.syscall.messages import SYSCALL_FAILED, SyscallSettledInError
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("call")
_TOOL = "communication.channel.send"
_FOLDER = PermissionRequirement(
    object=FilesystemPermissionObject(
        instance_id=InstanceId("local"),
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/srv/outside",
    ),
    level=PermissionLevel.READ_WRITE,
)


async def _ask(
    boundary: NativeRunOperationBoundary, executor: RunOwnedOperationExecutor
) -> PostedCommunicationMessage:
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as missing:
            await executor.require_permissions((_FOLDER,), reason="Write there")
    (card_id,) = missing.value.request_message_ids
    return boundary.state.communication.posted_message(card_id)


def _answer(
    card: PostedCommunicationMessage, decision: ApprovalDecision
) -> PostedCommunicationMessage:
    return card.model_copy(
        update={
            "message_id": MessageId("answer"),
            "reply_to": card.message_id,
            "content": InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=decision
                ),
            ),
        }
    )


def _settled(state: ContextState, outcome: OperationOutcome) -> ContextState:
    return with_operation(
        state,
        state.operations.require(_CALL).model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": outcome,
                "terminal_at": OccurredAt(11),
            }
        ),
    )


async def test_the_card_names_the_code_and_the_call_waits_on_it(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    assert isinstance(card.content, InteractionRequestContent)
    assert card.content.run_id is None
    assert card.origin is None
    assert card.code_run_id == str(CODE_RUN)
    authorization = boundary.state.operations.require(_CALL).authorization
    assert authorization is not None
    assert authorization.state is OperationAuthorizationState.AWAITING
    assert authorization.request_message_ids == (card.message_id,)


async def test_code_that_ended_cannot_ask(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    boundary.state = boundary.state.model_copy(
        update={
            "code_runs": boundary.state.code_runs.model_copy(update={"running": ()})
        }
    )
    before = boundary.state.communication
    async with boundary.coordinator.hold():
        with pytest.raises(PermissionUnavailableError):
            await executor.require_permissions((_FOLDER,), reason="Write there")
    assert boundary.state.communication == before


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda command: {"operation_id": None}, id="no-call"),
        pytest.param(
            lambda command: {"operation_id": OperationId("another")}, id="another-call"
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(update={"code_run_id": "another"})
            },
            id="another-code",
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(update={"code_run_id": None})
            },
            id="no-code",
        ),
    ],
)
async def test_a_card_without_a_run_needs_the_call_that_asks(
    tmp_path: Path, change: Callable[[AdmitPermissionApproval], dict[str, object]]
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    before = boundary.state
    await _ask(boundary, executor)
    (command,) = (
        item.data
        for item in boundary.commands
        if item.name == ADMIT_PERMISSION_APPROVAL
    )
    assert isinstance(command, AdmitPermissionApproval)
    assert decide_admit_permission_approval(command, before)
    with pytest.raises(ContextCommandRefused):
        decide_admit_permission_approval(
            command.model_copy(update=change(command)), before
        )


async def test_a_notice_belongs_to_a_new_card_and_never_asks(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    before = boundary.state
    await _ask(boundary, executor)
    (command,) = (
        item.data
        for item in boundary.commands
        if item.name == ADMIT_PERMISSION_APPROVAL
    )
    assert isinstance(command, AdmitPermissionApproval)
    elsewhere = command.post.model_copy(
        update={
            "message_id": MessageId("notice"),
            "channel_id": ChannelId("elsewhere"),
            "content": TextMessageContent(
                kind=MessageContentKind.TEXT, text="It waits on the Dashboard."
            ),
        }
    )
    for refused in (
        elsewhere.model_copy(update={"content": command.post.content}),
        elsewhere.model_copy(update={"channel_id": command.post.channel_id}),
        elsewhere.model_copy(update={"sender_endpoint_id": EndpointId("another")}),
    ):
        with pytest.raises(ContextCommandRefused, match="notice of a card"):
            decide_admit_permission_approval(
                command.model_copy(update={"notices": (refused,)}), before
            )
    # The card is there already: nobody is told of it a second time.
    assert not decide_admit_permission_approval(
        command.model_copy(update={"notices": (elsewhere,)}), boundary.state
    )


async def test_code_does_not_wait_on_the_card_of_a_run(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    step = boundary.executor(_TOOL, {}, operation_id=OperationId("step-call"))
    asked_by_run = await _ask(boundary, step)
    code = code_executor(boundary, _TOOL, operation_id=_CALL)
    asked_by_code = await _ask(boundary, code)
    assert asked_by_code.message_id != asked_by_run.message_id


async def test_each_call_of_code_waits_on_its_own_sandbox_card(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    first = code_executor(boundary, _TOOL, operation_id=_CALL)
    card = await _ask(boundary, first)
    second = code_executor(boundary, _TOOL, operation_id=OperationId("second"))
    other = await _ask(boundary, second)
    assert other.message_id != card.message_id
    for call, posted in ((_CALL, card), (OperationId("second"), other)):
        assert code_waits_on_card(boundary.state, posted.message_id)
        assert cards_of_one_code_call(boundary.state, call) == (posted.message_id,)


@pytest.mark.parametrize(
    ("answer", "in_settings", "in_workspace", "covered"),
    [
        (ApprovalDecision.APPROVE, False, False, False),
        (ApprovalDecision.DENY, False, False, False),
        (ApprovalDecision.TASK, False, True, True),
        (ApprovalDecision.ALWAYS, True, False, True),
        pytest.param(
            ApprovalDecision.ALWAYS, False, False, False, id="removed-from-settings"
        ),
    ],
)
async def test_only_a_grant_in_force_covers_the_card_of_another_call(
    tmp_path: Path,
    answer: ApprovalDecision,
    in_settings: bool,
    in_workspace: bool,
    covered: bool,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    other = await _ask(
        boundary, code_executor(boundary, _TOOL, operation_id=OperationId("second"))
    )
    assert isinstance(card.content, InteractionRequestContent)
    assert isinstance(card.content.request, ApprovalRequest)
    entries = card.content.request.always_allow
    assert entries
    communication = boundary.state.communication
    state = boundary.state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), _answer(card, answer))
            ),
            "workspace_grants": entries if in_workspace else (),
        }
    )
    standing = entries if in_settings else ()
    assert covered_by_a_standing_grant(state, other.message_id, standing) is covered


@pytest.mark.parametrize(
    ("decision", "inherited"),
    [(ApprovalDecision.APPROVE, False), (ApprovalDecision.TASK, True)],
)
async def test_a_child_does_not_inherit_a_stored_allow_once(
    tmp_path: Path, decision: ApprovalDecision, inherited: bool
) -> None:
    """Records of before hold a Workspace rule for an answer given once."""

    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    state = boundary.state
    record = state.record
    rule = ObjectPermissionRule(
        id="stored",
        object=_FOLDER.object,
        level=_FOLDER.level,
        lifetime=PermissionRuleLifetime.TASK,
        owner_context_id=record.context_id,
        goal_epoch=record.permission_goal_epoch,
        provenance=PermissionRuleProvenance.APPROVED_REQUEST,
        approval_message_id=card.message_id,
    )
    communication = state.communication
    parent = state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), _answer(card, decision))
            ),
            "record": record.model_copy(
                update={
                    "declarations": record.declarations.model_copy(
                        update={"permissions": PermissionConfiguration(rules=(rule,))}
                    )
                }
            ),
        }
    )
    _, rules = inherited_workspace_grants(parent, ContextId("child"))
    assert bool(rules) is inherited


@pytest.mark.parametrize(
    "outcome", [OperationOutcome.CANCELLED, OperationOutcome.FAILED]
)
async def test_a_card_expires_with_the_last_call_that_waits_on_it(
    tmp_path: Path, outcome: OperationOutcome
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(boundary, code_executor(boundary, _TOOL, operation_id=_CALL))
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    assert approval_still_applies(boundary.state, content, card.message_id)
    ended = _settled(boundary.state, outcome)
    assert not approval_still_applies(ended, content, card.message_id)


@pytest.mark.parametrize("from_code", [True, False])
async def test_a_stopped_host_leaves_the_waiting_call_open(
    tmp_path: Path, from_code: bool
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = (
        code_executor(boundary, _TOOL, operation_id=_CALL)
        if from_code
        else boundary.executor(_TOOL, {}, operation_id=_CALL)
    )
    boundary.state = with_operation(
        boundary.state,
        boundary.state.operations.require(_CALL).model_copy(
            update={"phase": OperationPhase.REQUEST_COMMITTED}
        ),
    )
    await _ask(boundary, executor)
    decision = settle_interrupted_operation(
        boundary.state.operations.require(_CALL), occurred_at=OccurredAt(12)
    )
    assert decision.command is None


class _AccessWithoutTheCode:
    """The Context admits no preparation for code that is gone."""

    async def preparation_state(self, _caller: object) -> ContextState:
        raise ContextAccessDenied("The code that made this call has ended")


@pytest.mark.parametrize("how", ["cancelled", "ended"])
async def test_code_gone_before_the_wait_leaves_the_call_that_asked_open(
    tmp_path: Path, how: str
) -> None:
    """Preparation posts the card; the wait begins only with the next attempt."""

    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    card = await _ask(boundary, executor)
    queue = boundary.state.code_runs
    (claim,) = queue.running
    boundary.state = boundary.state.model_copy(
        update={
            "code_runs": queue.model_copy(
                update={
                    "pending": tuple(
                        item.model_copy(update={"cancel_reason": "A person stopped it"})
                        for item in queue.pending
                    )
                }
                if how == "cancelled"
                else {
                    "pending": (),
                    "running": (),
                    "settled": (
                        CodeRunSettlement(
                            claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                        ),
                    ),
                }
            )
        }
    )
    end = anyio.Event()
    if how == "ended":
        end.set()
    executor = replace(executor, access=_AccessWithoutTheCode())
    with bind_code_end(end, _CALL), pytest.raises(AuthorizationWaitSuspended):
        await executor.require_permissions((_FOLDER,), reason="Write there")
    authorization = boundary.state.operations.require(_CALL).authorization
    assert authorization is not None
    assert authorization.state is OperationAuthorizationState.AWAITING
    assert authorization.request_message_ids == (card.message_id,)


async def test_a_call_of_code_has_no_run_to_borrow(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    assert executor.caller.run_id is None
    with pytest.raises(ContextAccessDenied):
        _ = executor.run_id
    assert isinstance(executor.operation_origin, CodeRunOperationOrigin)
    with pytest.raises(ValueError, match="origin"):
        replace(executor, origin_run_id=boundary.template.origin_run_id)


def _with_answer(
    state: ContextState, card: PostedCommunicationMessage, decision: ApprovalDecision
) -> ContextState:
    communication = state.communication
    return state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), _answer(card, decision))
            )
        }
    )


async def test_a_call_in_flight_asks_on_a_card_that_names_it(tmp_path: Path) -> None:
    """A spawned command's call has begun its effect; its card names the call."""

    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(
        boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
    )
    card = await _ask(boundary, executor)
    assert isinstance(card.content, InteractionRequestContent)
    assert card.content.in_flight_operation_id == _CALL
    # No pre-effect note: the call's effect has begun.
    assert boundary.state.operations.require(_CALL).authorization is None
    assert code_waits_on_card(boundary.state, card.message_id)
    assert cards_of_one_code_call(boundary.state, _CALL) == (card.message_id,)
    # Asking again while the card waits keeps the same card.
    again = await _ask(boundary, executor)
    assert again.message_id == card.message_id


async def test_the_answer_to_a_call_in_flight_is_found_again(tmp_path: Path) -> None:
    """Allow once on its card admits the call in flight, and no other call."""

    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(
        boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
    )
    card = await _ask(boundary, executor)
    assert not allowed_once_for_code_call(boundary.state, _CALL)
    answered = _with_answer(boundary.state, card, ApprovalDecision.APPROVE)
    assert allowed_once_for_code_call(answered, _CALL)
    assert not allowed_once_for_code_call(answered, OperationId("another"))
    # The answer is the call's own: no other call of code spends it.
    assert unspent_approval(answered, _FOLDER) is None


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda command: {"operation_id": OperationId("another")}, id="another-call"
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(
                    update={
                        "content": command.post.content.model_copy(
                            update={"in_flight_operation_id": OperationId("another")}
                        )
                    }
                )
            },
            id="names-another-call",
        ),
        pytest.param(
            lambda command: {
                "post": command.post.model_copy(
                    update={
                        "content": command.post.content.model_copy(
                            update={"in_flight_operation_id": None}
                        )
                    }
                )
            },
            id="names-no-call",
        ),
    ],
)
async def test_a_card_in_flight_needs_the_call_it_names(
    tmp_path: Path, change: Callable[[AdmitPermissionApproval], dict[str, object]]
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(
        boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
    )
    before = boundary.state
    await _ask(boundary, executor)
    (command,) = (
        item.data
        for item in boundary.commands
        if item.name == ADMIT_PERMISSION_APPROVAL
    )
    assert isinstance(command, AdmitPermissionApproval)
    assert decide_admit_permission_approval(command, before)
    with pytest.raises(ContextCommandRefused):
        decide_admit_permission_approval(
            command.model_copy(update=change(command)), before
        )


async def test_a_call_that_has_not_entered_cannot_ask_as_one_in_flight(
    tmp_path: Path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = code_executor(boundary, _TOOL, operation_id=_CALL)
    before = boundary.state
    await _ask(boundary, executor)
    (command,) = (
        item.data
        for item in boundary.commands
        if item.name == ADMIT_PERMISSION_APPROVAL
    )
    assert isinstance(command, AdmitPermissionApproval)
    named = command.post.model_copy(
        update={
            "content": command.post.content.model_copy(
                update={"in_flight_operation_id": _CALL}
            )
        }
    )
    with pytest.raises(ContextCommandRefused):
        decide_admit_permission_approval(
            command.model_copy(update={"post": named}), before
        )


async def test_a_card_in_flight_expires_when_its_call_ends(tmp_path: Path) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(
        boundary,
        code_executor(
            boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
        ),
    )
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    assert approval_still_applies(boundary.state, content, card.message_id)
    ended = _settled(boundary.state, OperationOutcome.CANCELLED)
    assert not approval_still_applies(ended, content, card.message_id)


_READ = OperationId("read")
_READ_RESULT = "operation.result.read"


async def _in_flight(
    tmp_path: Path, *, origin: MessageId = CODE_CLAIM
) -> tuple[ContextState, PostedCommunicationMessage]:
    """A call in flight that asked, and that the code of `origin` made."""

    boundary = NativeRunOperationBoundary(tmp_path)
    card = await _ask(
        boundary,
        code_executor(
            boundary, _TOOL, operation_id=_CALL, phase=OperationPhase.EXECUTING
        ),
    )
    call = boundary.state.operations.require(_CALL)
    state = with_operation(
        boundary.state,
        call.model_copy(
            update={"origin": CodeRunOperationOrigin(claim_message_id=origin)}
        ),
    )
    return state, card


def _reading(state: ContextState) -> ContextState:
    """The running code awaits the call by reading its result."""

    call = state.operations.require(_CALL)
    read = call.model_copy(
        update={
            "operation_id": _READ,
            "origin": CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
            "request": call.request.model_copy(
                update={
                    "name": SyscallName(_READ_RESULT),
                    "arguments": {"operation_id": str(_CALL)},
                }
            ),
        }
    )
    operations = state.operations
    return state.model_copy(
        update={
            "operations": operations.model_copy(
                update={"operations": (*operations.operations, read)}
            )
        }
    )


def _arrives(
    state: ContextState, card: PostedCommunicationMessage, message_id: str = "answer"
) -> ContextState:
    """The person's answer to the card becomes an input of the Context."""

    answer = _answer(card, ApprovalDecision.APPROVE).model_copy(
        update={"message_id": MessageId(message_id)}
    )
    entry = inbox_entry(
        answer.message_id,
        source_context_id=state.record.context_id,
        channel_id=answer.channel_id,
        body=answer,
    )
    communication = state.communication
    arrived = state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), answer)
            ),
            "inbox": InboxState(entries=(*state.inbox.entries, entry)),
        }
    )
    return settle_awaited_inputs(arrived, Message(meta=entry.frame.meta, data=answer))


def _fails(state: ContextState, operation_id: OperationId) -> ContextState:
    data = SyscallSettledInError(
        operation_id=operation_id,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code="ended",
            developer=DeveloperDiagnostic(summary="It ended."),
            agent_sentence="It ended.",
            details={},
        ),
    )
    meta = inbox_entry(
        MessageId("failed"),
        source_context_id=state.record.context_id,
        name=str(SYSCALL_FAILED),
    ).frame.meta
    settled = with_operation(
        state,
        state.operations.require(operation_id).model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.FAILED,
                "terminal_at": OccurredAt(11),
            }
        ),
    )
    return settle_awaited_inputs(settled, Message(meta=meta, data=data))


def _readers(state: ContextState) -> list[str | None]:
    return [
        None if item.claimed_by is None else item.claimed_by.consumer_id
        for item in state.inbox.entries
    ]


async def test_a_call_in_flight_takes_the_answers_to_its_cards(tmp_path: Path) -> None:
    """Its code lives, so no answer is an input of the Agent, even if it fails."""

    state, card = await _in_flight(tmp_path)
    second = card.model_copy(update={"message_id": MessageId("second-card")})
    communication = state.communication
    state = state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), second)
            )
        }
    )
    answered = _arrives(_arrives(state, card), second, "second-answer")
    assert _readers(answered) == [_CALL, _CALL]
    assert _readers(_fails(answered, _CALL)) == [_CALL, _CALL]


async def test_later_code_that_awaits_the_call_takes_the_answer(tmp_path: Path) -> None:
    """The code that started the call ended; the running code reads its result."""

    state, card = await _in_flight(tmp_path, origin=MessageId("ended-code"))
    answered = _arrives(_reading(state), card)
    assert _readers(answered) == [_READ]
    # Code that stops waiting before the call ended leaves the answer to the Agent.
    assert _readers(_fails(answered, _READ)) == [None]


async def test_no_code_waits_so_the_answer_is_an_input_of_the_agent(
    tmp_path: Path,
) -> None:
    state, card = await _in_flight(tmp_path, origin=MessageId("ended-code"))
    assert _readers(_arrives(state, card)) == [None]


async def test_the_answer_to_another_call_is_not_taken(tmp_path: Path) -> None:
    state, card = await _in_flight(tmp_path)
    assert isinstance(card.content, InteractionRequestContent)
    other = card.model_copy(
        update={
            "message_id": MessageId("other-card"),
            "content": card.content.model_copy(
                update={"in_flight_operation_id": OperationId("another")}
            ),
        }
    )
    communication = state.communication
    state = state.model_copy(
        update={
            "communication": with_messages(
                communication, (*communication.all_messages(), other)
            )
        }
    )
    assert _readers(_arrives(_reading(state), other)) == [None]
