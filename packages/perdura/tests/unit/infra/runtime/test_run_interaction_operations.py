"""Native interaction request admission normalizes user input at its boundary."""

import pytest
from helpers.communication_state import with_messages
from helpers.long_context_history import long_context
from helpers.native_run_communication import families, prepared_interaction
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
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
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.permissions import HostApprovalGrants, bind_approval_grants
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.kernel.run.task_grants import end_task_rules
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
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
    tmp_path,
) -> None:
    context, _, interactions = families(tmp_path)
    run = run_by_id(context.state, context.run_id)
    settings = run.configuration.settings.model_copy(
        update={"interaction_mode": RunInteractionMode.NON_INTERACTIVE}
    )
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={"settings": settings}
                )
            }
        )
    )
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Confirm report",
        },
    )
    request = context.state.communication.posted_message(posted["request_message_id"])
    assert (request.content.context_id, request.content.run_id) == (
        context.context_id,
        context.run_id,
    )
    assert request.origin == interactions.communication.origin
    response = interaction_response_for(context.state.communication, request.message_id)
    assert response.content.response.confirmed is True
    answer = await prepared_interaction(interactions, InteractionOperation.GET, posted)
    assert answer["confirmed"] is True


async def test_interaction_refuses_another_context_even_in_shared_channel(
    tmp_path,
) -> None:
    context, _, interactions = families(tmp_path)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Confirm report",
        },
    )
    communication = context.state.communication
    request = communication.posted_message(posted["request_message_id"])
    alien = request.model_copy(
        update={
            "content": request.content.model_copy(
                update={"context_id": ContextId("another-context")}
            )
        }
    )
    context.state = context.state.model_copy(
        update={"communication": with_messages(communication, (alien,))}
    )
    with pytest.raises(InteractionHandleError):
        await prepared_interaction(interactions, InteractionOperation.GET, posted)
    assert await prepared_interaction(
        interactions, InteractionOperation.STATE, posted
    ) == {"state": "invalid"}


@pytest.mark.parametrize(
    "phase", sorted(SETTLED_RUN_PHASES, key=lambda phase: phase.value)
)
async def test_unanswered_interaction_remains_pending_when_requesting_run_settles(
    tmp_path, phase
):
    context, _, interactions = families(tmp_path)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Confirm report",
        },
    )
    settled = long_context(runs=2, steps_per_run=1, messages_per_run=0).state.steps[0]
    current_step = context.state.steps[-1].model_copy(
        update={
            "terminal": settled.terminal,
            "terminal_message_id": MessageId("step-ended"),
            "terminal_at": context.clock(),
        }
    )
    context.state = context.state.with_execution(
        run_by_id(context.state, context.run_id).model_copy(update={"phase": phase}),
        step=current_step,
    )
    lifecycle = await prepared_interaction(
        interactions, InteractionOperation.STATE, posted
    )
    assert lifecycle["state"] == "awaiting_response"


async def test_noninteractive_choice_still_requires_an_actual_user_answer(tmp_path):
    context, _, interactions = families(tmp_path)
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update={
                                "interaction_mode": RunInteractionMode.NON_INTERACTIVE
                            }
                        )
                    }
                )
            }
        )
    )
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.CHOOSE_ONE,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Choose target",
            "question": "Where?",
            "options": [
                {"value": "one", "label": "One"},
                {"value": "two", "label": "Two"},
            ],
        },
    )
    assert (
        interaction_response_for(
            context.state.communication, posted["request_message_id"]
        )
        is None
    )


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
    tmp_path, operation, arguments, response, expected
):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    posted = await prepared_interaction(
        interactions, operation, {"channel_id": channel_id, **arguments}
    )
    command_id = CommandId("typed-user-answer")
    await context.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context.context_id,
                run_id=context.run_id,
                channel_id=channel_id,
                sender_endpoint_id=dashboard_endpoint_id(context.context_id),
                request_message_id=posted["request_message_id"],
                response_message_id=derive_message_id(command_id, 0),
                response=response,
                policy_message_ids=(),
                secret_bindings=(),
                occurred_at=context.clock(),
            ),
        )
    )
    command_count = len(context.commands)
    answer = await prepared_interaction(interactions, InteractionOperation.GET, posted)
    assert {name: answer[name] for name in expected} == expected
    assert len(context.commands) == command_count


def _resolve(context, channel_id, request_message_id, command_id, response):
    return context.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context.context_id,
                run_id=context.run_id,
                channel_id=channel_id,
                sender_endpoint_id=dashboard_endpoint_id(context.context_id),
                request_message_id=request_message_id,
                response_message_id=derive_message_id(command_id, 0),
                response=response,
                policy_message_ids=(),
                secret_bindings=(),
                occurred_at=context.clock(),
            ),
        )
    )


_PREFILLED_INPUT = {
    "title": "Release details",
    "fields": [
        {"key": "version", "label": "Version", "default": "2.4.0"},
        {"key": "channel", "label": "Channel", "default": "stable"},
    ],
}


async def test_declining_a_prefilled_input_returns_declined_without_values(tmp_path):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.COLLECT_INPUT,
        {"channel_id": channel_id, **_PREFILLED_INPUT},
    )
    await _resolve(
        context,
        channel_id,
        posted["request_message_id"],
        CommandId("declined-input"),
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            rejected=True,
            comment="Not this release",
        ),
    )

    answer = await prepared_interaction(interactions, InteractionOperation.GET, posted)

    assert answer["status"] == "declined"
    assert answer["comment"] == "Not this release"
    assert "values" not in answer


async def test_submitting_a_prefilled_input_returns_answered_with_the_values(tmp_path):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.COLLECT_INPUT,
        {"channel_id": channel_id, **_PREFILLED_INPUT},
    )
    await _resolve(
        context,
        channel_id,
        posted["request_message_id"],
        CommandId("submitted-input"),
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(
                InputAnswer(field_key="version", value="2.4.0"),
                InputAnswer(field_key="channel", value="stable"),
            ),
        ),
    )

    answer = await prepared_interaction(interactions, InteractionOperation.GET, posted)

    assert answer["status"] == "answered"
    assert answer["values"] == {"version": "2.4.0", "channel": "stable"}


async def test_a_decline_that_carries_the_prefilled_values_is_refused(tmp_path):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.COLLECT_INPUT,
        {"channel_id": channel_id, **_PREFILLED_INPUT},
    )

    with pytest.raises(ValueError):
        await _resolve(
            context,
            channel_id,
            posted["request_message_id"],
            CommandId("declined-input-with-values"),
            CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="version", value="2.4.0"),),
                rejected=True,
            ),
        )

    assert (
        interaction_response_for(
            context.state.communication, posted["request_message_id"]
        )
        is None
    )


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


def _remember_allow_once(context, request_id, grants):
    card = next(
        message
        for message in context.state.communication.all_messages()
        if message.message_id == request_id
        and isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )
    grants.grant(
        str(context.context_id),
        context.state.record.permission_goal_epoch,
        card.content.request.always_allow,
    )


async def _missing(interactions):
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (_missing_requirement(),), reason="Use the exact external target"
        )
    return refused.value.request_message_ids[0]


async def _approval_answer(context, request_id, decision):
    command_id = CommandId(f"answer:{request_id}:{decision.value}")
    await context.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context.context_id,
                run_id=context.run_id,
                channel_id=operator_channel_id(context.context_id),
                sender_endpoint_id=dashboard_endpoint_id(context.context_id),
                request_message_id=request_id,
                response_message_id=derive_message_id(command_id, 0),
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=decision
                ),
                policy_message_ids=(derive_message_id(command_id, 1),),
                secret_bindings=(),
                occurred_at=context.clock(),
            ),
        )
    )


async def test_missing_authority_fails_immediately_and_reuses_one_pending_request(
    tmp_path,
):
    context, _, interactions = families(tmp_path)
    before = tuple(
        message.message_id
        for message in context.state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
    )
    first = await _missing(interactions)
    context.operation_id = OperationId("second-effect")
    second = await _missing(interactions)
    assert first == second
    assert (
        sum(
            isinstance(message.content, InteractionRequestContent)
            and message.message_id not in before
            for message in context.state.communication.all_messages()
        )
        == 1
    )
    assert context.state.record.declarations.permissions.rules == ()


async def test_one_uncovered_vector_has_one_card_and_one_answer_grants_each_target(
    tmp_path,
):
    context, _, interactions = families(tmp_path)
    first = _missing_requirement()
    second = _missing_requirement("/srv/other-target.txt")
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (first, second), reason="Send to both recipients"
        )
    assert len(set(refused.value.request_message_ids)) == 1
    request_id = refused.value.request_message_ids[0]
    await _approval_answer(context, request_id, ApprovalDecision.APPROVE)
    grants = HostApprovalGrants()
    with bind_approval_grants(
        grants, str(context.context_id), context.state.record.permission_goal_epoch
    ):
        _remember_allow_once(context, request_id, grants)
        context.operation_id = OperationId("retry-vector")
        await interactions.require_permissions(
            (first, second), reason="Send to both recipients"
        )
        assert context.state.record.declarations.permissions.rules == ()
        cards = [
            message
            for message in context.state.communication.all_messages()
            if isinstance(message.content, InteractionRequestContent)
            and isinstance(message.content.request, ApprovalRequest)
        ]
        assert len(cards) == 1


async def test_overlapping_vectors_reuse_pending_pairs_without_duplicate_cards(
    tmp_path,
):
    context, _, interactions = families(tmp_path)
    retained = await _missing(interactions)
    first = _missing_requirement()
    second = _missing_requirement("/srv/other-target.txt")
    context.operation_id = OperationId("overlapping-vector")
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions(
            (first, second), reason="Use both targets"
        )
    assert refused.value.request_message_ids[0] == retained
    assert refused.value.request_message_ids[1] != retained
    cards = [
        message.content.request
        for message in context.state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]
    assert len(cards) == 2
    assert (
        sum(
            first in permission.requirements
            for card in cards
            for permission in card.permissions
        )
        == 1
    )
    assert (
        sum(
            second in permission.requirements
            for card in cards
            for permission in card.permissions
        )
        == 1
    )


async def test_never_refuses_without_a_pending_approval(tmp_path):
    context, _, interactions = families(tmp_path)
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update={
                                "interaction_mode": RunInteractionMode.NON_INTERACTIVE,
                                "approval": ApprovalPolicy.NEVER,
                            }
                        )
                    }
                )
            }
        )
    )
    before = context.state.communication.all_messages()
    with pytest.raises(PermissionDeniedError):
        await interactions.require_permissions(
            (_missing_requirement(),), reason="Use external target"
        )
    [card] = [
        item
        for item in context.state.communication.all_messages()
        if item not in before and isinstance(item.content, InteractionRequestContent)
    ]
    assert isinstance(card.content.request, ApprovalRequest)
    assert not card.content.request.waits_for_decision
    assert context.state.record.declarations.permissions.rules == ()


async def test_declining_is_final_for_the_object_and_level_in_this_goal(tmp_path):
    context, _, interactions = families(tmp_path)
    first = await _missing(interactions)
    await _approval_answer(context, first, ApprovalDecision.DENY)
    assert context.state.record.declarations.permissions.rules == ()
    context.operation_id = OperationId("later-effect")
    before = context.state.communication.all_messages()
    with pytest.raises(PermissionDeniedError):
        await interactions.require_permissions(
            (_missing_requirement(),), reason="Use the exact external target"
        )
    assert context.state.communication.all_messages() == before
    context.state = end_task_rules(context.state)
    assert await _missing(interactions) != first


async def test_allow_once_permits_a_repeat_without_a_stored_rule(tmp_path):
    context, _, interactions = families(tmp_path)
    request = await _missing(interactions)
    await _approval_answer(context, request, ApprovalDecision.APPROVE)
    grants = HostApprovalGrants()
    with bind_approval_grants(
        grants, str(context.context_id), context.state.record.permission_goal_epoch
    ):
        _remember_allow_once(context, request, grants)
        await interactions.require_permissions(
            (_missing_requirement(),), reason="Use it again"
        )
        await interactions.require_permissions(
            (_missing_requirement(),), reason="Use it again"
        )
        assert context.state.record.declarations.permissions.rules == ()


async def test_stale_goal_approval_cannot_create_current_authority(tmp_path):
    context, _, interactions = families(tmp_path)
    request = await _missing(interactions)
    context.state = end_task_rules(context.state)
    with pytest.raises(ContextCommandRefused):
        await _approval_answer(context, request, ApprovalDecision.APPROVE)
    assert context.state.record.declarations.permissions.rules == ()


async def test_existing_approval_handle_retrieval_is_read_only(tmp_path):
    context, _, interactions = families(tmp_path)
    request = await _missing(interactions)
    before = tuple(context.commands)
    result = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_APPROVAL,
        {
            "channel_id": operator_channel_id(context.context_id),
            "permissions": [
                PermissionRequest(
                    requirements=(_missing_requirement(),),
                    reason="Retrieve retained approval",
                ).model_dump(mode="json")
            ],
        },
    )
    assert result["request_message_id"] == request
    assert tuple(context.commands) == before


async def test_noninteractive_account_use_still_needs_the_real_operator_answer(
    tmp_path,
):
    context, _, interactions = families(tmp_path)
    run = run_by_id(context.state, context.run_id)
    context.state = context.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(
                            update={
                                "interaction_mode": RunInteractionMode.NON_INTERACTIVE
                            }
                        )
                    }
                )
            }
        )
    )
    target = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=IMProfileOwner.context(context.context_id),
        platform="email",
        profile_name="mail",
        account_identity="buyer@example.test",
        service_identity="mail.example.test",
    )
    requirement = PermissionRequirement(object=target, level=PermissionLevel.READ)
    with pytest.raises(PermissionRequiredError) as pending:
        await interactions.require_permissions(
            (requirement,), reason="Read the exact account"
        )
    [request_id] = pending.value.request_message_ids
    assert context.state.record.declarations.permissions.rules == ()
    await _approval_answer(context, request_id, ApprovalDecision.ALWAYS)
    await interactions.require_permissions(
        (requirement,), reason="Continue the same exact account use"
    )
    [rule] = context.state.record.declarations.permissions.rules
    assert rule.object == target
    assert rule.level is PermissionLevel.READ
