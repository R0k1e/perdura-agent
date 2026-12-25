"""Native interaction request admission normalizes user input at its boundary."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.code_call_cards import (
    answer,
    call_of,
    interact,
    messages,
    posted,
    requests,
    response,
)
from helpers.code_call_operations import (
    CodeCallContext,
    open_code_call_context,
    open_code_call_context_in_mode,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    ChooseOneResponse,
    CollectInputResponse,
    ConfirmationResponse,
    InputAnswer,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequest,
    PermissionRequiredError,
    PermissionRequirement,
)
from perdura.abi.tool.async_result import InteractionHandleError
from perdura.infra.runtime.execution.run_interaction_operations import (
    interaction_request,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.permissions import HostApprovalGrants, bind_approval_grants
from perdura.kernel.context.rows import OPERATION, context_of, context_record
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
)


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


@pytest.fixture
async def unattended(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context_in_mode(
        tmp_path, RunInteractionMode.NON_INTERACTIVE
    )
    try:
        yield opened
    finally:
        await opened.held.close()


def _channel(context: CodeCallContext) -> str:
    return str(operator_channel_id(context.context_id))


async def _confirmation(context: CodeCallContext):
    return await interact(
        context,
        InteractionOperation.REQUEST_CONFIRMATION,
        {"channel_id": _channel(context), "title": "Confirm report"},
    )


def test_confirmation_is_a_canonical_typed_request() -> None:
    request = interaction_request(
        InteractionOperation.REQUEST_CONFIRMATION,
        {"title": "Send the report", "body": "Ready for review"},
    )
    assert request.intent is InteractionIntent.CONFIRMATION
    assert request.title == "Send the report"


def test_secret_card_uses_context_scope() -> None:
    request = interaction_request(
        InteractionOperation.COLLECT_SECRET,
        {"title": "Credential", "scope": "context", "fields": ["token"]},
    )
    assert request.intent is InteractionIntent.COLLECT_SECRET


@pytest.mark.parametrize("scope", ["instance", "job", "task"])
def test_secret_card_refuses_other_scope(scope: str) -> None:
    with pytest.raises(ValueError):
        interaction_request(
            InteractionOperation.COLLECT_SECRET,
            {"title": "Credential", "scope": scope, "fields": ["token"]},
        )


async def test_confirmation_is_posted_with_exact_owner_and_answered_at_mint(
    unattended,
) -> None:
    context = unattended
    descriptor = await _confirmation(context)
    request = await posted(context, descriptor["request_message_id"])
    assert (request.content.context_id, request.content.run_id) == (
        context.context_id,
        None,
    )
    assert request.origin is None
    assert request.code_run_id == str(context.claim.code_run_id)
    answered = await response(context, request.message_id)
    assert answered.content.response.confirmed is True
    result = await interact(context, InteractionOperation.GET, descriptor)
    assert result["confirmed"] is True


async def test_interaction_refuses_another_context_even_in_shared_channel(
    context,
) -> None:
    descriptor = await _confirmation(context)
    request = await posted(context, descriptor["request_message_id"])
    alien = request.model_copy(
        update={
            "content": request.content.model_copy(
                update={"context_id": ContextId("another-context")}
            )
        }
    )
    await context.held.store.step(lambda tx: tx.put(alien))
    with pytest.raises(InteractionHandleError):
        await interact(context, InteractionOperation.GET, descriptor)
    assert await interact(context, InteractionOperation.STATE, descriptor) == {
        "state": "invalid"
    }


@pytest.mark.parametrize(
    "outcome",
    [CodeRunOutcome.CANCELLED, CodeRunOutcome.FAILED, CodeRunOutcome.SUCCEEDED],
)
async def test_unanswered_interaction_remains_pending_when_requesting_run_settles(
    context, outcome
):
    descriptor = await _confirmation(context)
    await context.held.ends(context.claim, outcome=outcome)
    context.claim = await context.held.runs("later", context.inference)
    lifecycle = await interact(context, InteractionOperation.STATE, descriptor)
    assert lifecycle["state"] == "awaiting_response"


async def test_noninteractive_choice_still_requires_an_actual_user_answer(unattended):
    descriptor = await interact(
        unattended,
        InteractionOperation.CHOOSE_ONE,
        {
            "channel_id": _channel(unattended),
            "title": "Choose target",
            "question": "Where?",
            "options": [
                {"value": "one", "label": "One"},
                {"value": "two", "label": "Two"},
            ],
        },
    )
    assert await response(unattended, descriptor["request_message_id"]) is None


@pytest.mark.parametrize(
    ("operation", "arguments", "response", "expected"),
    [
        (
            InteractionOperation.REQUEST_CONFIRMATION,
            {"title": "Confirm"},
            ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION,
                confirmed=False,
                comment="Cancelled",
            ),
            {"status": "declined", "confirmed": False, "comment": "Cancelled"},
        ),
        (
            InteractionOperation.CHOOSE_ONE,
            {
                "title": "Choose",
                "question": "Which?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE,
                selected_value="two",
                custom_text="A detail",
            ),
            {"status": "answered", "value": "two", "other_text": "A detail"},
        ),
        (
            InteractionOperation.COLLECT_INPUT,
            {"title": "Details", "fields": [{"key": "name", "label": "Name"}]},
            CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="name", value="Avery"),),
            ),
            {"status": "answered", "values": {"name": "Avery"}},
        ),
    ],
)
async def test_get_preserves_typed_user_answer_without_writing(
    context, operation, arguments, response, expected
):
    descriptor = await interact(
        context, operation, {"channel_id": _channel(context), **arguments}
    )
    await answer(context, descriptor["request_message_id"], response)
    command_count = len(context.commands)
    before = await messages(context)
    result = await interact(context, InteractionOperation.GET, descriptor)
    assert {name: result[name] for name in expected} == expected
    assert len(context.commands) == command_count
    assert await messages(context) == before


_PREFILLED_INPUT = {
    "title": "Release details",
    "fields": [
        {"key": "version", "label": "Version", "default": "2.4.0"},
        {"key": "channel", "label": "Channel", "default": "stable"},
    ],
}


async def _prefilled(context: CodeCallContext):
    return await interact(
        context,
        InteractionOperation.COLLECT_INPUT,
        {"channel_id": _channel(context), **_PREFILLED_INPUT},
    )


async def test_declining_a_prefilled_input_returns_declined_without_values(context):
    descriptor = await _prefilled(context)
    await answer(
        context,
        descriptor["request_message_id"],
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            rejected=True,
            comment="Not this release",
        ),
    )

    result = await interact(context, InteractionOperation.GET, descriptor)

    assert result["status"] == "declined"
    assert result["comment"] == "Not this release"
    assert "values" not in result


async def test_submitting_a_prefilled_input_returns_answered_with_the_values(context):
    descriptor = await _prefilled(context)
    await answer(
        context,
        descriptor["request_message_id"],
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(
                InputAnswer(field_key="version", value="2.4.0"),
                InputAnswer(field_key="channel", value="stable"),
            ),
        ),
    )

    result = await interact(context, InteractionOperation.GET, descriptor)

    assert result["status"] == "answered"
    assert result["values"] == {"version": "2.4.0", "channel": "stable"}


async def test_a_decline_that_carries_the_prefilled_values_is_refused(context):
    descriptor = await _prefilled(context)

    with pytest.raises(ValueError):
        await answer(
            context,
            descriptor["request_message_id"],
            CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="version", value="2.4.0"),),
                rejected=True,
            ),
        )

    assert await response(context, descriptor["request_message_id"]) is None


def _missing_requirement(path: str = "/srv/external-target.txt"):
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE,
    )


async def _call(context: CodeCallContext):
    """One call of code, which asks for what it lacks as often as it tries."""

    return await call_of(context, "deployment.start")


async def _require(
    context, call, *requirements, reason="Use the exact external target"
):
    async with context.coordinator.hold():
        await call.require_permissions(requirements, reason=reason)


async def _missing(context, call):
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, call, _missing_requirement())
    return refused.value.request_message_ids[0]


async def _epoch(context: CodeCallContext) -> int:
    return await context.rows(lambda rows: context_of(rows).permission_goal_epoch)


async def _rules(context: CodeCallContext):
    return (await context.rows(context_record)).declarations.permissions.rules


async def _approval_answer(context, request_id, decision):
    await answer(
        context,
        request_id,
        ApprovalResponse(intent=InteractionIntent.APPROVAL, decision=decision),
    )


async def _remember_allow_once(context, request_id, grants):
    card = (await requests(context))[request_id]
    grants.grant(str(context.context_id), await _epoch(context), card.always_allow)


async def _new_goal(context: CodeCallContext) -> None:
    """The Context closes and opens again, which ends what its goal asked for."""

    epoch = await _epoch(context)
    open_calls = await context.rows(lambda rows: rows.where(OPERATION, "open", "1"))
    for call in open_calls:
        await context.held.breaks(call)
    await context.held.ends(context.claim)
    await context.held.concludes(context.inference)
    await context.held.closes()
    await context.held.reopens()
    assert await _epoch(context) != epoch


async def test_missing_authority_fails_immediately_and_reuses_one_pending_request(
    context,
):
    before = set(await requests(context))
    call = await _call(context)
    first = await _missing(context, call)
    second = await _missing(context, call)
    assert first == second
    assert set(await requests(context)) - before == {first}
    assert await _rules(context) == ()


async def test_one_uncovered_vector_has_one_card_and_one_answer_grants_each_target(
    context,
):
    first = _missing_requirement()
    second = _missing_requirement("/srv/other-target.txt")
    call = await _call(context)
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, call, first, second, reason="Send to both recipients")
    assert len(set(refused.value.request_message_ids)) == 1
    request_id = refused.value.request_message_ids[0]
    await _approval_answer(context, request_id, ApprovalDecision.APPROVE)
    grants = HostApprovalGrants()
    with bind_approval_grants(grants, str(context.context_id), await _epoch(context)):
        await _remember_allow_once(context, request_id, grants)
        await _require(context, call, first, second, reason="Send to both recipients")
        assert await _rules(context) == ()
        assert len(await requests(context)) == 1


async def test_overlapping_vectors_reuse_pending_pairs_without_duplicate_cards(
    context,
):
    call = await _call(context)
    retained = await _missing(context, call)
    first = _missing_requirement()
    second = _missing_requirement("/srv/other-target.txt")
    with pytest.raises(PermissionRequiredError) as refused:
        await _require(context, call, first, second, reason="Use both targets")
    assert refused.value.request_message_ids[0] == retained
    assert refused.value.request_message_ids[1] != retained
    cards = tuple((await requests(context)).values())
    assert len(cards) == 2
    for requirement in (first, second):
        assert (
            sum(
                requirement in permission.requirements
                for card in cards
                for permission in card.permissions
            )
            == 1
        )


async def test_never_refuses_without_a_pending_approval(unattended):
    unattended.approval = ApprovalPolicy.NEVER
    before = await messages(unattended)
    call = await _call(unattended)
    with pytest.raises(PermissionDeniedError):
        await _require(unattended, call, _missing_requirement())
    [card] = [item for item in await messages(unattended) if item not in before]
    assert not card.content.request.waits_for_decision
    assert await _rules(unattended) == ()


async def test_declining_is_final_for_the_object_and_level_in_this_goal(context):
    first = await _missing(context, await _call(context))
    await _approval_answer(context, first, ApprovalDecision.DENY)
    assert await _rules(context) == ()
    later = await _call(context)
    before = await messages(context)
    with pytest.raises(PermissionDeniedError):
        await _require(context, later, _missing_requirement())
    assert await messages(context) == before
    await _new_goal(context)
    context.inference = await context.held.answers(await context.held.hears("Go"))
    context.claim = await context.held.runs("again", context.inference)
    assert await _missing(context, await _call(context)) != first


async def test_allow_once_permits_a_repeat_without_a_stored_rule(context):
    call = await _call(context)
    request = await _missing(context, call)
    await _approval_answer(context, request, ApprovalDecision.APPROVE)
    grants = HostApprovalGrants()
    with bind_approval_grants(grants, str(context.context_id), await _epoch(context)):
        await _remember_allow_once(context, request, grants)
        for _ in range(2):
            await _require(context, call, _missing_requirement(), reason="Use it again")
        assert await _rules(context) == ()


async def test_stale_goal_approval_cannot_create_current_authority(context):
    request = await _missing(context, await _call(context))
    await _new_goal(context)
    with pytest.raises(ContextCommandRefused):
        await _approval_answer(context, request, ApprovalDecision.APPROVE)
    assert await _rules(context) == ()


async def test_existing_approval_handle_retrieval_is_read_only(context):
    request = await _missing(context, await _call(context))
    before = await messages(context)
    result = await interact(
        context,
        InteractionOperation.REQUEST_APPROVAL,
        {
            "channel_id": _channel(context),
            "permissions": [
                PermissionRequest(
                    requirements=(_missing_requirement(),),
                    reason="Retrieve retained approval",
                ).model_dump(mode="json")
            ],
        },
    )
    assert result["request_message_id"] == request
    assert await messages(context) == before


async def test_noninteractive_account_use_still_needs_the_real_operator_answer(
    unattended,
):
    context = unattended
    target = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=IMProfileOwner.context(context.context_id),
        platform="email",
        profile_name="mail",
        account_identity="buyer@example.test",
        service_identity="mail.example.test",
    )
    requirement = PermissionRequirement(object=target, level=PermissionLevel.READ)
    call = await _call(context)
    with pytest.raises(PermissionRequiredError) as pending:
        await _require(context, call, requirement, reason="Read the exact account")
    [request_id] = pending.value.request_message_ids
    assert await _rules(context) == ()
    await _approval_answer(context, request_id, ApprovalDecision.ALWAYS)
    await _require(
        context, call, requirement, reason="Continue the same exact account use"
    )
    [rule] = await _rules(context)
    assert rule.object == target
    assert rule.level is PermissionLevel.READ
