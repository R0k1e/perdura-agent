"""A call of code asks, waits and expires on the proof of its own CodeRun."""

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.execution.syscall_wait import bind_code_end
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.communication.card_queries import (
    allowed_once_for_call,
    approval_still_applies,
    cards_of_call,
    code_waits_on_card,
    covered_by_a_standing_grant,
    unspent_approval,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    ResolveInteraction,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    INPUT,
    MESSAGE,
    context_of,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.syscall.interrupted_operation_recovery import (
    settle_interrupted_operation,
)
from perdura.primitive.identities import (
    CommandId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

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
_OTHER = _FOLDER.model_copy(
    update={"object": _FOLDER.object.model_copy(update={"path": "/srv/elsewhere"})}
)


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _code_call(
    context: CodeCallContext,
    *,
    phase: OperationPhase = OperationPhase.REQUEST_COMMITTED,
) -> tuple[OperationId, RunOwnedOperationExecutor]:
    call = await context.records_call(_TOOL, phase=phase)
    return call.operation_id, context.executor(call)


async def _ask(
    context: CodeCallContext,
    executor: RunOwnedOperationExecutor,
    requirement: PermissionRequirement = _FOLDER,
) -> PostedCommunicationMessage:
    async with context.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as missing:
            await executor.require_permissions((requirement,), reason="Write there")
    (card_id,) = missing.value.request_message_ids
    return await context.rows(lambda rows: rows.get(MESSAGE, str(card_id)))


async def _answer(
    context: CodeCallContext,
    card: PostedCommunicationMessage,
    decision: ApprovalDecision,
    response: str = "answer",
) -> None:
    """The person answers one card on the Dashboard."""

    await context.held.happens(
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=context.context_id,
            run_id=None,
            channel_id=operator_channel_id(context.context_id),
            sender_endpoint_id=dashboard_endpoint_id(context.context_id),
            request_message_id=card.message_id,
            response_message_id=MessageId(response),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
            policy_message_ids=(MessageId(f"{response}:policy"),),
            secret_bindings=(),
            occurred_at=OccurredAt(context.held.time),
        ),
    )


async def _applies(context: CodeCallContext, card: PostedCommunicationMessage) -> bool:
    content = card.content
    assert isinstance(content, InteractionRequestContent)
    return await context.rows(
        lambda rows: approval_still_applies(
            rows, context_of(rows), content, card.message_id
        )
    )


def _refused_first(
    context: CodeCallContext,
    change: Callable[[AdmitPermissionApproval], dict[str, object]],
) -> list[AdmitPermissionApproval]:
    """Send a changed admission before the one asked for; it must be refused."""

    tried: list[AdmitPermissionApproval] = []

    async def before(command: Command) -> None:
        if command.name != ADMIT_PERMISSION_APPROVAL:
            return
        assert isinstance(command.data, AdmitPermissionApproval)
        changed = command.data.model_copy(update=change(command.data))
        held = await context.held.store.everything()
        with pytest.raises(ContextCommandRefused):
            await context.held.submit(
                context.context_id,
                Command(
                    command_id=CommandId(f"changed:{command.command_id}"),
                    name=command.name,
                    data=changed,
                ),
            )
        assert await context.held.store.everything() == held
        tried.append(changed)

    context.before_commit = before
    return tried


async def test_the_card_names_the_code_and_the_call_waits_on_it(
    context: CodeCallContext,
) -> None:
    call, executor = await _code_call(context)
    card = await _ask(context, executor)
    assert isinstance(card.content, InteractionRequestContent)
    assert card.content.run_id is None
    assert card.origin is None
    assert card.code_run_id == str(context.claim.code_run_id)
    authorization = (await context.held.call(call)).authorization
    assert authorization is not None
    assert authorization.state is OperationAuthorizationState.AWAITING
    assert authorization.request_message_ids == (card.message_id,)


async def _messages(context: CodeCallContext) -> tuple[PostedCommunicationMessage, ...]:
    return await context.rows(lambda rows: rows.all(MESSAGE))


async def test_code_that_ended_cannot_ask(context: CodeCallContext) -> None:
    _, executor = await _code_call(context)
    await context.held.store.step(
        lambda tx: tx.delete(tx.get(CODE_RUN_CLAIM, str(context.claim.claim_id)))
    )
    before = await _messages(context)
    async with context.coordinator.hold():
        with pytest.raises(PermissionUnavailableError):
            await executor.require_permissions((_FOLDER,), reason="Write there")
    assert await _messages(context) == before


@pytest.mark.parametrize("policy", [ApprovalPolicy.ON_REQUEST, ApprovalPolicy.NEVER])
async def test_a_call_of_cancelled_work_gets_no_card(
    context: CodeCallContext, policy: ApprovalPolicy
) -> None:
    _, executor = await _code_call(context)
    await context.held.stops()
    context.approval = policy
    before = await _messages(context)
    async with context.coordinator.hold():
        with pytest.raises(
            (PermissionUnavailableError, PermissionDeniedError)
        ) as refused:
            await executor.require_permissions((_FOLDER,), reason="Write there")
    if policy is ApprovalPolicy.NEVER:
        # Nobody is asked, so the policy is what refuses.
        assert isinstance(refused.value, PermissionDeniedError)
    else:
        assert isinstance(refused.value, PermissionUnavailableError)
        assert refused.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
    assert refused.value.requirements == (_FOLDER,)
    assert await _messages(context) == before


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
    context: CodeCallContext,
    change: Callable[[AdmitPermissionApproval], dict[str, object]],
) -> None:
    _, executor = await _code_call(context)
    tried = _refused_first(context, change)
    await _ask(context, executor)
    assert len(tried) == 1


async def test_each_call_of_code_waits_on_its_own_sandbox_card(
    context: CodeCallContext,
) -> None:
    first, asking = await _code_call(context)
    card = await _ask(context, asking)
    second, asking_too = await _code_call(context)
    other = await _ask(context, asking_too)
    assert other.message_id != card.message_id
    for call, posted in ((first, card), (second, other)):
        assert await context.rows(
            lambda rows, posted=posted: code_waits_on_card(rows, posted.message_id)
        )
        assert await context.rows(
            lambda rows, call=call: cards_of_call(rows, call)
        ) == (posted.message_id,)


@pytest.mark.parametrize(
    ("answer", "in_settings", "covered"),
    [
        (ApprovalDecision.APPROVE, False, False),
        (ApprovalDecision.DENY, False, False),
        (ApprovalDecision.TASK, False, True),
        (ApprovalDecision.ALWAYS, True, True),
        pytest.param(ApprovalDecision.ALWAYS, False, False, id="removed-from-settings"),
    ],
)
async def test_only_a_grant_in_force_covers_the_card_of_another_call(
    context: CodeCallContext,
    answer: ApprovalDecision,
    in_settings: bool,
    covered: bool,
) -> None:
    _, asking = await _code_call(context)
    card = await _ask(context, asking)
    _, asking_too = await _code_call(context)
    other = await _ask(context, asking_too)
    assert isinstance(card.content, InteractionRequestContent)
    assert isinstance(card.content.request, ApprovalRequest)
    entries = card.content.request.always_allow
    assert entries
    await _answer(context, card, answer)
    standing = entries if in_settings else ()
    assert (
        await context.rows(
            lambda rows: covered_by_a_standing_grant(
                rows, context_of(rows), other.message_id, standing
            )
        )
        is covered
    )


@pytest.mark.parametrize(
    "outcome", [OperationOutcome.CANCELLED, OperationOutcome.FAILED]
)
async def test_a_card_expires_with_the_last_call_that_waits_on_it(
    context: CodeCallContext, outcome: OperationOutcome
) -> None:
    call, asking = await _code_call(context)
    card = await _ask(context, asking)
    assert await _applies(context, card)
    await context.held.breaks(await context.held.call(call), outcome)
    assert not await _applies(context, card)


async def test_a_stopped_host_leaves_the_waiting_call_open(
    context: CodeCallContext,
) -> None:
    call, asking = await _code_call(context)
    await _ask(context, asking)
    decision = settle_interrupted_operation(
        await context.held.call(call), occurred_at=OccurredAt(12)
    )
    assert decision.command is None


class _AccessWithoutTheCode:
    """The Context admits no preparation for code that is gone."""

    async def preparation_state(self, _caller: object) -> ContextNow:
        raise ContextAccessDenied("The code that made this call has ended")


@pytest.mark.parametrize("how", ["cancelled", "ended"])
async def test_code_gone_before_the_wait_leaves_the_call_that_asked_open(
    context: CodeCallContext, how: str
) -> None:
    """Preparation posts the card; the wait begins only with the next attempt."""

    call, executor = await _code_call(context)
    card = await _ask(context, executor)
    end = anyio.Event()
    if how == "ended":
        await context.held.ends(context.claim)
        end.set()
    else:
        await context.held.store.step(
            lambda tx: tx.put(
                tx.get(CODE_RUN, str(context.claim.code_run_id)).model_copy(
                    update={"cancel_reason": "A person stopped it"}
                )
            )
        )
    executor = replace(executor, access=_AccessWithoutTheCode())
    with bind_code_end(end, call), pytest.raises(AuthorizationWaitSuspended):
        await executor.require_permissions((_FOLDER,), reason="Write there")
    authorization = (await context.held.call(call)).authorization
    assert authorization is not None
    assert authorization.state is OperationAuthorizationState.AWAITING
    assert authorization.request_message_ids == (card.message_id,)


async def test_a_call_in_flight_asks_on_a_card_that_names_it(
    context: CodeCallContext,
) -> None:
    """A spawned command's call has begun its effect; its card names the call."""

    call, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    assert isinstance(card.content, InteractionRequestContent)
    assert card.content.in_flight_operation_id == call
    # No pre-effect note: the call's effect has begun.
    assert (await context.held.call(call)).authorization is None
    assert await context.rows(lambda rows: code_waits_on_card(rows, card.message_id))
    assert await context.rows(lambda rows: cards_of_call(rows, call)) == (
        card.message_id,
    )
    # Asking again while the card waits keeps the same card.
    again = await _ask(context, executor)
    assert again.message_id == card.message_id


async def test_the_answer_to_a_call_in_flight_is_found_again(
    context: CodeCallContext,
) -> None:
    """Allow once on its card admits the call in flight, and no other call."""

    call, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    assert not await context.rows(lambda rows: allowed_once_for_call(rows, call))
    await _answer(context, card, ApprovalDecision.APPROVE)
    assert await context.rows(lambda rows: allowed_once_for_call(rows, call))
    assert not await context.rows(
        lambda rows: allowed_once_for_call(rows, OperationId("another"))
    )
    # The answer is the call's own: no other call of code spends it.
    assert (
        await context.rows(
            lambda rows: unspent_approval(rows, context_of(rows), _FOLDER)
        )
        is None
    )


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
    context: CodeCallContext,
    change: Callable[[AdmitPermissionApproval], dict[str, object]],
) -> None:
    _, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    tried = _refused_first(context, change)
    await _ask(context, executor)
    assert len(tried) == 1


async def test_a_call_that_has_not_entered_cannot_ask_as_one_in_flight(
    context: CodeCallContext,
) -> None:
    call, executor = await _code_call(context)

    def in_flight(command: AdmitPermissionApproval) -> dict[str, object]:
        content = command.post.content.model_copy(
            update={"in_flight_operation_id": call}
        )
        return {"post": command.post.model_copy(update={"content": content})}

    tried = _refused_first(context, in_flight)
    await _ask(context, executor)
    assert len(tried) == 1


async def test_a_card_in_flight_expires_when_its_call_ends(
    context: CodeCallContext,
) -> None:
    call, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    assert await _applies(context, card)
    await context.held.breaks(await context.held.call(call), OperationOutcome.CANCELLED)
    assert not await _applies(context, card)


async def _reading(context: CodeCallContext, call: OperationId, **made: object):
    """Running code awaits the call by reading its result."""

    return await context.records_call(
        "operation.result.read",
        {"operation_id": str(call)},
        phase=OperationPhase.EXECUTING,
        **made,
    )


async def _takers(context: CodeCallContext, *answers: str) -> list[str | None]:
    """Who took each answer: the waiting call, or nobody so the Agent reads it."""

    entries = await context.rows(lambda rows: rows.all(INPUT))
    by_source = {str(entry.source_message_id): entry for entry in entries}
    return [
        None if (claim := by_source[answer].claimed_by) is None else claim.consumer_id
        for answer in answers
    ]


async def test_a_call_in_flight_takes_the_answers_to_its_cards(
    context: CodeCallContext,
) -> None:
    """Its code lives, so no answer is an input of the Agent, even if it fails."""

    call, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    second = await _ask(context, executor, _OTHER)
    assert second.message_id != card.message_id
    await _answer(context, card, ApprovalDecision.APPROVE)
    await _answer(context, second, ApprovalDecision.APPROVE, "second-answer")
    assert await _takers(context, "answer", "second-answer") == [call, call]
    await context.held.breaks(await context.held.call(call))
    assert await _takers(context, "answer", "second-answer") == [call, call]


async def test_later_code_that_awaits_the_call_takes_the_answer(
    context: CodeCallContext,
) -> None:
    """The code that started the call ended; the running code reads its result."""

    call, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    await context.held.ends(context.claim)
    later = await context.held.runs("later", context.inference)
    read = await _reading(context, call, claim=later)
    await _answer(context, card, ApprovalDecision.APPROVE)
    assert await _takers(context, "answer") == [read.operation_id]
    # Code that stops waiting before the call ended leaves the answer to the Agent.
    await context.held.breaks(read)
    assert await _takers(context, "answer") == [None]


async def test_no_code_waits_so_the_answer_is_an_input_of_the_agent(
    context: CodeCallContext,
) -> None:
    _, executor = await _code_call(context, phase=OperationPhase.EXECUTING)
    card = await _ask(context, executor)
    await context.held.ends(context.claim)
    await _answer(context, card, ApprovalDecision.APPROVE)
    assert await _takers(context, "answer") == [None]


async def test_the_answer_to_another_call_is_not_taken(
    context: CodeCallContext,
) -> None:
    call, _ = await _code_call(context, phase=OperationPhase.EXECUTING)
    elsewhere = await context.held.runs("elsewhere", context.inference)
    another = await context.records_call(
        _TOOL, phase=OperationPhase.EXECUTING, claim=elsewhere
    )
    other = await _ask(context, context.executor(another))
    await context.held.ends(elsewhere)
    await _reading(context, call)
    await _answer(context, other, ApprovalDecision.APPROVE)
    assert await _takers(context, "answer") == [None]
