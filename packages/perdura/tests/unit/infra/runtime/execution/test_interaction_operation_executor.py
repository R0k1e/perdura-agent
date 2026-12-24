"""Native interaction contracts merged from the fixed-scope executor matrices.

Family tests use real Context command definitions and reducers. Aggregation,
recorded-source admission and cancellation are covered by the Run wrapper suite.
"""

import asyncio
from dataclasses import dataclass, replace

import pytest
from helpers.interaction_support import RejectingInteractionSupport
from helpers.native_run_communication import (
    NoIMSessions,
    families,
    prepared_interaction,
)
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChooseManyResponse,
    ChooseOneResponse,
    CollectInputResponse,
    ConfirmationResponse,
    InputAnswer,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner, contribution_owner_chain
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ContextPermissionObject,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequest,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.async_result import InteractionHandleError
from perdura.abi.tool.communication_message import (
    read_channel_messages,
    send_to_channel,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    AddChannelMember,
    CreateChannel,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
)
from perdura.kernel.communication.queries import (
    context_operator_channel,
    interaction_response_for,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants, bind_approval_grants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    OperationId,
)

FIRST = PermissionRequirement(
    object=ContextPermissionObject(
        instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("external-one")
    ),
    level=PermissionLevel.READ_WRITE,
)
SECOND = PermissionRequirement(
    object=NetworkEndpointPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.HOST,
        host="api.example.com",
        port=443,
    ),
    level=PermissionLevel.READ_WRITE,
)
THIRD = PermissionRequirement(
    object=ContextPermissionObject(
        instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("external-two")
    ),
    level=PermissionLevel.READ_WRITE,
)


def _outside(path: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE,
    )


OUT_A = _outside("/srv/one.txt")
OUT_B = _outside("/srv/two.txt")
OUT_C = _outside("/srv/three.txt")


def rule(
    context_id,
    requirement=FIRST,
    *,
    level=PermissionLevel.READ_WRITE,
    identity="operator-rule",
):
    return ObjectPermissionRule(
        id=identity,
        object=requirement.object,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def configure(
    context,
    *,
    rules=(),
    mode=SandboxMode.WORKSPACE_WRITE,
    approval=ApprovalPolicy.ON_REQUEST,
    network=True,
    interaction_mode=RunInteractionMode.INTERACTIVE,
):
    record = context.state.record
    record = record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={
                    "permissions": PermissionConfiguration(rules=rules),
                    "settings": record.declarations.settings.model_copy(
                        update={"interaction_mode": interaction_mode}
                    ),
                }
            )
        }
    )
    resolved = resolve_context(ContextLineage(nodes=(record,)))
    settings = resolved.settings.model_copy(
        update={
            "sandbox": mode,
            "approval": approval,
            "network": network,
            "interaction_mode": interaction_mode,
        }
    )
    context.state = context.state.model_copy(update={"record": record})
    context.state = context.state.with_execution(
        run_by_id(context.state, context.run_id).model_copy(
            update={"configuration": resolved.model_copy(update={"settings": settings})}
        )
    )


def permission(requirement=FIRST):
    return PermissionRequest(
        requirements=(requirement,), reason="Requested release"
    ).model_dump(mode="json")


async def ask(context, interactions, *permissions, operation_id="approval"):
    context.operation_id = OperationId(operation_id)
    return await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_APPROVAL,
        {
            "channel_id": operator_channel_id(context.context_id),
            "permissions": list(permissions),
        },
    )


async def prepared_owned_interaction(executor, operation, arguments):
    context = NativeProviderContext(executor)
    prepared = await executor.prepare_interaction(operation, arguments, context)
    async with executor.coordinator.hold():
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(context)


def requests(context):
    return {
        item.message_id: item.content.request
        for item in context.state.communication.all_messages()
        if isinstance(item.content, InteractionRequestContent)
        and isinstance(item.content.request, ApprovalRequest)
    }


def answers(context):
    return [
        item.content.response.decision
        for item in context.state.communication.all_messages()
        if isinstance(item.content, InteractionResponseContent)
        and isinstance(item.content.response, ApprovalResponse)
    ]


class _Sandbox:
    def __init__(self, boundary):
        self.boundary = boundary
        self.count = 0
        self.dispatcher = VFSDispatcher()
        self.dispatcher.register_kernel_ops(
            tuple(PrimitiveExecutionProvider().ops()),
            owner=contribution_owner_chain(
                context_lineage=(boundary.state.record.context_id,)
            )[0],
        )

    async def sys_call(self, name: str, arguments: JsonObject):
        self.count += 1
        executor = self.boundary.executor(
            name, arguments, operation_id=OperationId(f"public-{self.count}")
        )
        result = await self.dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            NativeProviderContext(executor),
        )
        return result.value


async def test_concrete_channel_helpers_cross_the_composed_provider_boundary(tmp_path):
    boundary = NativeRunOperationBoundary(tmp_path)
    sandbox = _Sandbox(boundary)
    channel = operator_channel_id(boundary.state.record.context_id)
    set_sandbox_ctx(sandbox)
    try:
        message = await send_to_channel(channel, "Native public crossing")
        page = await read_channel_messages(channel, limit=10)
    finally:
        set_sandbox_ctx(None)
    assert (
        message.message_id == boundary.state.communication.all_messages()[-1].message_id
    )
    assert page["messages"][0]["data"]["text"] == "Native public crossing"
    assert len(boundary.commands) == 1


@pytest.mark.parametrize(
    ("operation", "arguments", "expected"),
    [
        (
            InteractionOperation.COLLECT_INPUT,
            {
                "title": "Profile",
                "body": "Values",
                "fields": [
                    {
                        "key": "name",
                        "label": "Name",
                        "description": "Display name",
                        "required": False,
                        "multiline": True,
                        "default": "Avery",
                    }
                ],
            },
            {
                "intent": "collect_input",
                "title": "Profile",
                "body": "Values",
                "fields": [
                    {
                        "key": "name",
                        "label": "Name",
                        "description": "Display name",
                        "required": False,
                        "multiline": True,
                        "default": "Avery",
                    }
                ],
                "submit_label": "",
            },
        ),
        (
            InteractionOperation.REQUEST_CONFIRMATION,
            {"title": "Release", "body": "Continue?", "comment_placeholder": "Reason"},
            {
                "intent": "confirmation",
                "title": "Release",
                "body": "Continue?",
                "comment_placeholder": "Reason",
            },
        ),
        (
            InteractionOperation.COLLECT_SECRET,
            {
                "title": "Credential",
                "body": "Token",
                "fields": [{"name": "api_token", "label": "API token"}],
                "scope": "context",
            },
            {
                "intent": "collect_secret",
                "title": "Credential",
                "body": "Token",
                "fields": [
                    {
                        "key": "api_token",
                        "label": "API token",
                        "description": "",
                        "required": True,
                    }
                ],
                "scope": "context",
            },
        ),
        (
            InteractionOperation.CHOOSE_ONE,
            {
                "title": "Target",
                "body": "Choose",
                "question": "Where?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
            {
                "intent": "choose_one",
                "title": "Target",
                "body": "Choose",
                "question": "Where?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
        ),
        (
            InteractionOperation.CHOOSE_MANY,
            {
                "title": "Target",
                "question": "Where?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
            {
                "intent": "choose_many",
                "title": "Target",
                "body": "",
                "question": "Where?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
        ),
    ],
)
async def test_create_preserves_every_public_request_field(
    tmp_path, operation, arguments, expected
):
    context, _, interactions = families(tmp_path)
    descriptor = await prepared_interaction(
        interactions,
        operation,
        {"channel_id": operator_channel_id(context.context_id), **arguments},
    )
    posted = context.state.communication.posted_message(
        descriptor["request_message_id"]
    )
    if operation is InteractionOperation.REQUEST_CONFIRMATION:
        expected = {**expected, "allow_comment": True, "cancel_label": None}
    elif operation is InteractionOperation.COLLECT_SECRET:
        expected = {key: value for key, value in expected.items() if key != "scope"}
        expected = {
            **expected,
            "proposed_scope": "context",
            "submit_label": "",
        }
    elif operation in {
        InteractionOperation.CHOOSE_ONE,
        InteractionOperation.CHOOSE_MANY,
    }:
        expected = {
            **expected,
            "options": [
                {**item, "description": "", "preview": ""}
                for item in expected["options"]
            ],
        }
    assert posted.content.request.model_dump(mode="json") == expected
    assert descriptor == {
        "request_message_id": posted.message_id,
        "interaction_intent": expected["intent"],
    }
    assert len(context.commands) == 1
    before = len(context.commands)
    lifecycle = await prepared_interaction(
        interactions, InteractionOperation.GET, descriptor
    )
    assert lifecycle["state"] == "awaiting_response"
    assert (
        await prepared_interaction(interactions, InteractionOperation.STATE, descriptor)
        == lifecycle
    )
    assert len(context.commands) == before


@pytest.mark.parametrize("confirmed", [True, False])
async def test_confirmation_get_preserves_the_typed_boolean_decision(
    tmp_path, confirmed
):
    await typed_answer(
        tmp_path,
        InteractionOperation.REQUEST_CONFIRMATION,
        {"title": "Continue"},
        ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION,
            confirmed=confirmed,
            comment="A comment",
        ),
        {"confirmed": confirmed, "comment": "A comment"},
    )


@pytest.mark.parametrize(
    ("operation", "response", "expected"),
    [
        (
            InteractionOperation.CHOOSE_ONE,
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE,
                selected_value="one",
                custom_text="",
            ),
            {"value": "one", "other_text": ""},
        ),
        (
            InteractionOperation.CHOOSE_ONE,
            ChooseOneResponse(
                intent=InteractionIntent.CHOOSE_ONE,
                selected_value=None,
                custom_text="Custom choice",
            ),
            {"value": None, "other_text": "Custom choice"},
        ),
        (
            InteractionOperation.CHOOSE_MANY,
            ChooseManyResponse(
                intent=InteractionIntent.CHOOSE_MANY,
                selected_values=("one", "two"),
                custom_text="More",
            ),
            {"values": ["one", "two"], "other_text": "More"},
        ),
    ],
)
async def test_choice_answer_preserves_selected_values_and_custom_text(
    tmp_path, operation, response, expected
):
    await typed_answer(
        tmp_path,
        operation,
        {
            "title": "Choose",
            "question": "Which?",
            "options": [
                {"value": "one", "label": "One"},
                {"value": "two", "label": "Two"},
            ],
        },
        response,
        expected,
    )


async def test_input_get_projects_values_without_writing(tmp_path):
    await typed_answer(
        tmp_path,
        InteractionOperation.COLLECT_INPUT,
        {"title": "Details", "fields": [{"key": "name", "label": "Name"}]},
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="name", value="Avery"),),
        ),
        {"values": {"name": "Avery"}},
    )


async def typed_answer(root, operation, arguments, response, expected):
    context, _, interactions = families(root)
    channel = operator_channel_id(context.context_id)
    posted = await prepared_interaction(
        interactions, operation, {"channel_id": channel, **arguments}
    )
    command_id = CommandId("user-answer")
    await context.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=context.context_id,
                run_id=context.run_id,
                channel_id=channel,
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
    before = len(context.commands)
    result = await prepared_interaction(interactions, InteractionOperation.GET, posted)
    assert {key: result[key] for key in expected} == expected
    assert result["message_id"] == derive_message_id(command_id, 0)
    assert len(context.commands) == before


@pytest.mark.parametrize(
    "arguments",
    [
        {"request_message_id": "missing", "interaction_intent": "approval"},
        {"request_message_id": "", "interaction_intent": "approval"},
        {"request_message_id": "missing", "interaction_intent": "unknown"},
    ],
)
async def test_invalid_descriptor_has_one_error_domain_and_invalid_state(
    tmp_path, arguments
):
    context, _, interactions = families(tmp_path)
    with pytest.raises(InteractionHandleError):
        await prepared_interaction(interactions, InteractionOperation.GET, arguments)
    assert await prepared_interaction(
        interactions, InteractionOperation.STATE, arguments
    ) == {"state": "invalid"}
    assert context.commands == []


async def test_intent_mismatch_is_invalid_without_mutating_communication(tmp_path):
    context, _, interactions = families(tmp_path)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.COLLECT_INPUT,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Details",
            "fields": [{"key": "name", "label": "Name"}],
        },
    )
    bad = {**posted, "interaction_intent": "approval"}
    before = len(context.commands)
    with pytest.raises(InteractionHandleError):
        await prepared_interaction(interactions, InteractionOperation.GET, bad)
    assert await prepared_interaction(
        interactions, InteractionOperation.STATE, bad
    ) == {"state": "invalid"}
    assert len(context.commands) == before


@pytest.mark.parametrize("mode", tuple(RunInteractionMode))
async def test_confirmation_mint_obeys_interaction_mode_and_choices_require_a_user(
    tmp_path, mode
):
    context, _, interactions = families(tmp_path)
    configure(context, interaction_mode=mode)
    posted = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {"channel_id": operator_channel_id(context.context_id), "title": "Continue?"},
    )
    response = interaction_response_for(
        context.state.communication, posted["request_message_id"]
    )
    if mode is RunInteractionMode.INTERACTIVE:
        assert response is None
    else:
        assert response.content.response.confirmed is True
    context.operation_id = OperationId("choose")
    choice = await prepared_interaction(
        interactions,
        InteractionOperation.CHOOSE_ONE,
        {
            "channel_id": operator_channel_id(context.context_id),
            "title": "Choose",
            "question": "Which?",
            "options": [
                {"value": "one", "label": "One"},
                {"value": "two", "label": "Two"},
            ],
        },
    )
    assert (
        interaction_response_for(
            context.state.communication, choice["request_message_id"]
        )
        is None
    )


async def test_approval_freezes_the_exact_object_and_level(tmp_path):
    context, _, interactions = families(tmp_path)
    posted = await ask(context, interactions, permission(OUT_A))
    request = requests(context)[posted["request_message_id"]]
    assert request.permissions == (
        PermissionRequest(requirements=(OUT_A,), reason="Requested release"),
    )
    assert request.goal_epoch == context.state.record.permission_goal_epoch


async def test_one_ask_deduplicates_and_wider_ask_only_mints_missing_permissions(
    tmp_path,
):
    context, _, interactions = families(tmp_path)
    first = await ask(
        context, interactions, permission(OUT_A), permission(OUT_A), permission(OUT_B)
    )
    request = requests(context)[first["request_message_id"]]
    assert tuple(
        item for group in request.permissions for item in group.requirements
    ) == (OUT_A, OUT_B)
    before = len(context.commands)
    again = await ask(
        context,
        interactions,
        permission(OUT_B),
        permission(OUT_A),
        operation_id="again",
    )
    assert again == first
    assert len(context.commands) == before
    wider = await ask(
        context,
        interactions,
        permission(FIRST),
        permission(OUT_C),
        operation_id="wider",
    )
    assert wider != first
    assert tuple(
        item
        for group in requests(context)[wider["request_message_id"]].permissions
        for item in group.requirements
    ) == (OUT_C,)
    assert len(requests(context)) == 2


@pytest.mark.parametrize("stored", [False, True])
async def test_in_sandbox_objects_are_filtered_and_a_leaving_is_asked(tmp_path, stored):
    context, _, interactions = families(tmp_path)
    configure(
        context,
        rules=(rule(context.context_id),) if stored else (),
    )
    posted = await ask(context, interactions, permission(), permission(OUT_A))
    pending = requests(context)[posted["request_message_id"]]
    assert tuple(
        item for group in pending.permissions for item in group.requirements
    ) == (OUT_A,)
    assert answers(context) == []


async def test_never_refuses_a_leaving_without_a_card(tmp_path):
    context, _, interactions = families(tmp_path)
    configure(context, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError):
        await ask(context, interactions, permission(), permission(OUT_A))
    assert context.commands == []
    assert answers(context) == []


@pytest.mark.parametrize("permissions", [[], None, "tool"])
async def test_an_ask_that_lists_no_permission_is_refused(tmp_path, permissions):
    context, _, interactions = families(tmp_path)
    with pytest.raises(ValueError):
        await prepared_interaction(
            interactions,
            InteractionOperation.REQUEST_APPROVAL,
            {
                "channel_id": operator_channel_id(context.context_id),
                "permissions": permissions,
            },
        )
    assert context.commands == []


@pytest.mark.parametrize(
    ("requirement", "mode", "approval", "network", "outcome"),
    [
        (
            FIRST,
            SandboxMode.WORKSPACE_WRITE,
            ApprovalPolicy.ON_REQUEST,
            True,
            "available",
        ),
        (FIRST, SandboxMode.READ_ONLY, ApprovalPolicy.NEVER, False, "available"),
        (FIRST, SandboxMode.FULL_ACCESS, ApprovalPolicy.ON_REQUEST, True, "available"),
        (
            SECOND,
            SandboxMode.WORKSPACE_WRITE,
            ApprovalPolicy.ON_REQUEST,
            True,
            "available",
        ),
        (SECOND, SandboxMode.READ_ONLY, ApprovalPolicy.NEVER, True, "available"),
        (SECOND, SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST, False, "card"),
        (SECOND, SandboxMode.FULL_ACCESS, ApprovalPolicy.NEVER, False, "denied"),
        (OUT_A, SandboxMode.FULL_ACCESS, ApprovalPolicy.NEVER, True, "available"),
        (OUT_A, SandboxMode.FULL_ACCESS, ApprovalPolicy.ON_REQUEST, False, "available"),
        (OUT_A, SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER, True, "denied"),
        (OUT_A, SandboxMode.READ_ONLY, ApprovalPolicy.NEVER, True, "denied"),
        (OUT_A, SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ON_REQUEST, True, "card"),
        (OUT_A, SandboxMode.READ_ONLY, ApprovalPolicy.ON_REQUEST, True, "card"),
    ],
)
async def test_approval_follows_sandbox_leavings(
    tmp_path, requirement, mode, approval, network, outcome
):
    context, _, interactions = families(tmp_path)
    configure(context, mode=mode, approval=approval, network=network)
    if outcome == "denied":
        with pytest.raises(PermissionDeniedError):
            await ask(context, interactions, permission(requirement))
        assert requests(context) == {}
    elif outcome == "available":
        with pytest.raises(ValueError, match="already"):
            await ask(context, interactions, permission(requirement))
        assert requests(context) == {}
    else:
        posted = await ask(context, interactions, permission(requirement))
        assert requests(context)[posted["request_message_id"]].permissions[
            0
        ].requirements == (requirement,)
    assert answers(context) == []


async def test_a_stored_all_objects_rule_does_not_decide_sandbox_effects(tmp_path):
    context, _, interactions = families(tmp_path)
    broad = ObjectPermissionRule(
        id="operator-full",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=context.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    configure(context, rules=(broad,))
    await interactions.require_permissions((FIRST, SECOND), reason="Use exact objects")
    assert requests(context) == {}
    assert context.commands == []
    with pytest.raises(PermissionRequiredError):
        await interactions.require_permissions((OUT_A,), reason="Leave the sandbox")
    assert len(requests(context)) == 1


async def test_unrelated_advance_reuses_the_card_and_a_task_answer_authorizes_a_fresh_attempt(
    tmp_path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = boundary.executor(
        "deployment.start", {}, operation_id=OperationId("waiting-operation")
    )
    grants = HostApprovalGrants()
    with bind_approval_grants(
        grants, str(executor.context_id), boundary.state.record.permission_goal_epoch
    ):
        waiter = asyncio.create_task(
            executor.require_permissions((OUT_A,), reason="Release")
        )
    request_id = None
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            cards = requests(boundary.family)
            if cards:
                request_id = next(iter(cards))
                break
            if waiter.done():
                break
            await asyncio.sleep(0.01)
    assert request_id is not None
    assert not waiter.done()
    _, _, interactions = families(tmp_path / "unrelated")
    interactions = replace(
        interactions,
        context=boundary.family,
        communication=replace(interactions.communication, context=boundary.family),
        live_permissions=ContextLivePermissions(
            boundary.family.context_id, boundary.family
        ),
    )
    boundary.family.operation_id = OperationId("unrelated-confirmation")
    await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {
            "channel_id": operator_channel_id(executor.context_id),
            "title": "Unrelated",
            "body": "Continue?",
        },
    )
    assert tuple(requests(boundary.family)) == (request_id,)
    with pytest.raises(PermissionRequiredError) as refused:
        await interactions.require_permissions((OUT_A,), reason="Release")
    assert refused.value.request_message_ids == (request_id,)
    command_id = CommandId("user-one-time-rule")
    await boundary.family.submit(
        Command(
            command_id=command_id,
            name=RESOLVE_INTERACTION,
            data=ResolveInteraction(
                context_id=executor.context_id,
                run_id=executor.run_id,
                channel_id=operator_channel_id(executor.context_id),
                sender_endpoint_id=dashboard_endpoint_id(executor.context_id),
                request_message_id=request_id,
                response_message_id=derive_message_id(command_id, 0),
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.TASK
                ),
                policy_message_ids=(),
                secret_bindings=(),
                occurred_at=boundary.family.clock(),
            ),
        )
    )
    await waiter
    assert boundary.state.record.declarations.permissions.rules == ()
    with bind_approval_grants(
        grants, str(executor.context_id), boundary.state.record.permission_goal_epoch
    ):
        await executor.require_permissions((OUT_A,), reason="Release")
    assert tuple(requests(boundary.family)) == (request_id,)


async def test_one_recorded_approval_operation_names_one_atomic_card_in_commit_order(
    tmp_path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    arguments = {
        "channel_id": operator_channel_id(boundary.family.context_id),
        "permissions": [permission(FIRST), permission(OUT_A), permission(OUT_B)],
    }
    before = {item.message_id for item in boundary.state.communication.all_messages()}
    executor = boundary.executor(
        InteractionOperation.REQUEST_APPROVAL.value,
        arguments,
        operation_id=OperationId("grouped-approval"),
    )
    descriptor = await prepared_owned_interaction(
        executor, InteractionOperation.REQUEST_APPROVAL, arguments
    )
    cards = tuple(
        item.message_id
        for item in boundary.state.communication.all_messages()
        if item.message_id not in before
        and isinstance(item.content, InteractionRequestContent)
    )
    assert len(cards) == 1
    assert executor.committed_message_ids == cards
    assert descriptor["request_message_id"] == cards[0]
    assert tuple(
        item
        for group in requests(boundary.family)[cards[0]].permissions
        for item in group.requirements
    ) == (OUT_A, OUT_B)
    reader_arguments = {
        "request_message_id": cards[0],
        "interaction_intent": "approval",
    }
    reader = boundary.executor(
        InteractionOperation.STATE.value,
        reader_arguments,
        operation_id=OperationId("read-grouped-approval"),
    )
    await prepared_owned_interaction(
        reader, InteractionOperation.STATE, reader_arguments
    )
    assert reader.committed_message_ids == ()


async def test_unsupported_exact_provider_route_refuses_before_request_commit(tmp_path):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    endpoint_id = im_session_endpoint_id("feishu", "account", "room")
    owner = IMProfileOwner.instance()
    command_id = CommandId("provider-endpoint")
    await context.submit(
        Command(
            command_id=command_id,
            name=REGISTER_ENDPOINT,
            data=RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="feishu",
                        connection="account",
                        session="room",
                        name="Feishu",
                        owner_context_id=context.context_id,
                        profile_id=gateway_profile_id(owner, "feishu", "account"),
                        profile_owner=owner,
                    ),
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=context.clock(),
            ),
        )
    )
    member_id = CommandId("provider-member")
    await context.submit(
        Command(
            command_id=member_id,
            name=ADD_MEMBER,
            data=AddChannelMember(
                channel_id=channel_id,
                endpoint_id=endpoint_id,
                message_id=derive_message_id(member_id, 0),
                occurred_at=context.clock(),
            ),
        )
    )
    identity = IMAccountPermissionIdentity(
        principal="native-account", service="feishu-native"
    )
    profile_id = gateway_profile_id(owner, "feishu", "account")

    class BoundAccount(NoIMSessions):
        def bound_account_permission_identity(
            self, *, profile_id: object, owner: IMProfileOwner
        ):
            if (
                profile_id
                != gateway_profile_id(IMProfileOwner.instance(), "feishu", "account")
                or owner != IMProfileOwner.instance()
            ):
                raise PermissionError("No exact provider account identity is admitted")
            return identity

    bound = BoundAccount()
    with pytest.raises(PermissionError):
        bound.bound_account_permission_identity(
            profile_id=profile_id, owner=IMProfileOwner.context(context.context_id)
        )
    interactions = replace(
        interactions,
        communication=replace(interactions.communication, im_admission=bound),
    )
    refusal = ValueError("Provider declines this interaction kind")
    support = RejectingInteractionSupport(refusal)
    interactions = replace(interactions, interaction_support=support)
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name="account",
        account_identity=identity.principal,
        service_identity=identity.service,
    )
    configure(
        context,
        rules=(
            rule(
                context.context_id,
                PermissionRequirement(
                    object=MessagingCounterpartPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        account=account,
                        counterpart_kind=MessagingCounterpartKind.CHAT,
                        counterpart_id="room",
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
                identity="owned-counterpart",
            ),
        ),
    )
    before = tuple(context.commands)
    with pytest.raises(ValueError) as failure:
        await prepared_interaction(
            interactions,
            InteractionOperation.CHOOSE_MANY,
            {
                "channel_id": channel_id,
                "title": "Select",
                "question": "Which?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
        )
    assert failure.value is refusal
    assert tuple(context.commands) == before
    assert [endpoint for endpoint, _interaction in support.calls] == [endpoint_id]


@dataclass
class Ancestry:
    nodes: tuple[ContextRecord, ...]
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True

    async def lineage(self, context_id):
        return ContextLineage(
            nodes=self.nodes,
            sandbox=self.sandbox,
            approval=self.approval,
            network=self.network,
        )

    def resolve_lineage(self, lineage):
        return resolve_context(lineage)


@pytest.mark.parametrize("depth", [1, 3])
@pytest.mark.parametrize("local_none", [False, True])
async def test_recursive_continuing_authority_and_local_none_use_the_same_live_resolver(
    tmp_path, depth, local_none
):
    context, _, interactions = families(tmp_path)
    current = context.state.record
    nodes = []
    previous = None
    for index in range(depth):
        identity = ContextId(f"ancestor-{index}")
        permissions = PermissionConfiguration(
            rules=(rule(identity),) if index == 0 else ()
        )
        nodes.append(
            current.model_copy(
                update={
                    "context_id": identity,
                    "parent_context_id": previous,
                    "declarations": current.declarations.model_copy(
                        update={"permissions": permissions}
                    ),
                }
            )
        )
        previous = identity
    current = current.model_copy(
        update={
            "parent_context_id": previous,
            "declarations": current.declarations.model_copy(
                update={
                    "permissions": PermissionConfiguration(
                        rules=(
                            rule(
                                context.context_id,
                                level=PermissionLevel.NONE,
                                identity="local-none",
                            ),
                        )
                        if local_none
                        else ()
                    )
                }
            ),
        }
    )
    nodes.append(current)
    context.state = context.state.model_copy(update={"record": current})
    context.state = context.state.with_execution(
        run_by_id(context.state, context.run_id).model_copy(
            update={
                "configuration": resolve_context(ContextLineage(nodes=tuple(nodes)))
            }
        )
    )
    ancestry = Ancestry(tuple(nodes))
    interactions = replace(
        interactions,
        live_permissions=ContextLivePermissions(context.context_id, ancestry),
    )
    await interactions.require_permissions(
        (FIRST,), reason="Use inherited exact object"
    )
    ancestry.approval = ApprovalPolicy.NEVER
    with pytest.raises(PermissionDeniedError):
        await interactions.require_permissions(
            (OUT_A,), reason="Leave despite an ancestor rule"
        )
    [explanation] = requests(context).values()
    assert not explanation.waits_for_decision
    assert explanation.permissions[0].requirements == (OUT_A,)
    assert answers(context) == []


@pytest.mark.parametrize(
    ("run_is_member", "user_is_member"), [(True, True), (True, False), (False, True)]
)
async def test_approval_uses_named_channel_and_requires_both_run_and_user_membership(
    tmp_path, run_is_member, user_is_member
):
    context, _, interactions = families(tmp_path)
    channel_id = ChannelId("selected-channel")
    create_id = CommandId("create-selected")
    await context.submit(
        Command(
            command_id=create_id,
            name=CREATE_CHANNEL,
            data=CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName("Selected")
                ),
                message_id=derive_message_id(create_id, 0),
                occurred_at=context.clock(),
            ),
        )
    )
    endpoints = []
    if run_is_member:
        endpoints.append(
            run_by_id(context.state, context.run_id).responsible_endpoint_id
        )
    if user_is_member:
        endpoints.append(dashboard_endpoint_id(context.context_id))
    for index, endpoint_id in enumerate(endpoints):
        member_id = CommandId(f"member-selected-{index}")
        await context.submit(
            Command(
                command_id=member_id,
                name=ADD_MEMBER,
                data=AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint_id,
                    message_id=derive_message_id(member_id, 0),
                    occurred_at=context.clock(),
                ),
            )
        )
    before = tuple(context.commands)
    arguments = {"channel_id": channel_id, "permissions": [permission(OUT_A)]}
    if run_is_member and user_is_member:
        result = await prepared_interaction(
            interactions, InteractionOperation.REQUEST_APPROVAL, arguments
        )
        posted = context.state.communication.posted_message(
            result["request_message_id"]
        )
        assert posted.channel_id == channel_id
        assert len(context.commands) == len(before) + 1
    else:
        with pytest.raises(PermissionError):
            await prepared_interaction(
                interactions, InteractionOperation.REQUEST_APPROVAL, arguments
            )
        assert tuple(context.commands) == before


async def test_named_channel_approval_keeps_the_next_default_operator_interaction_addressable(
    tmp_path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    context = boundary.family
    selected = ChannelId("external-discussion")
    user = dashboard_endpoint_id("other-user")
    register = CommandId("other-reader")
    await context.submit(
        Command(
            command_id=register,
            name=REGISTER_ENDPOINT,
            data=RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=user,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        connection="default",
                        session="other-user",
                        name="Other reader",
                        owner_context_id=None,
                        profile_id=None,
                        profile_owner=None,
                    ),
                ),
                message_id=derive_message_id(register, 0),
                occurred_at=context.clock(),
            ),
        )
    )
    create = CommandId("external-discussion-create")
    await context.submit(
        Command(
            command_id=create,
            name=CREATE_CHANNEL,
            data=CreateChannel(
                channel=ChannelDefinition(
                    channel_id=selected, name=ChannelName("Discussion")
                ),
                message_id=derive_message_id(create, 0),
                occurred_at=context.clock(),
            ),
        )
    )
    for index, endpoint in enumerate(
        (run_by_id(context.state, context.run_id).responsible_endpoint_id, user)
    ):
        member = CommandId(f"external-discussion-member-{index}")
        await context.submit(
            Command(
                command_id=member,
                name=ADD_MEMBER,
                data=AddChannelMember(
                    channel_id=selected,
                    endpoint_id=endpoint,
                    message_id=derive_message_id(member, 0),
                    occurred_at=context.clock(),
                ),
            )
        )
    sandbox = _Sandbox(boundary)
    approval = await sandbox.sys_call(
        InteractionOperation.REQUEST_APPROVAL.value,
        {"channel_id": selected, "permissions": [permission(OUT_A)]},
    )
    assert (
        context.state.communication.posted_message(
            approval["request_message_id"]
        ).channel_id
        == selected
    )
    # The ordinary operator reader can also read the selected Channel.
    assert context.state.communication.is_member(
        selected, dashboard_endpoint_id(context.context_id)
    )
    default = context_operator_channel(context.state.communication, context.context_id)
    assert default.definition.channel_id == operator_channel_id(context.context_id)
    confirmation = await sandbox.sys_call(
        InteractionOperation.REQUEST_CONFIRMATION.value,
        {"channel_id": default.definition.channel_id, "title": "Next operator request"},
    )
    assert context.state.communication.posted_message(
        confirmation["request_message_id"]
    ).channel_id == operator_channel_id(context.context_id)
    assert context.state.communication.is_member(selected, user)


@pytest.mark.parametrize("missing", ["channel", "context", "operator"])
async def test_operator_identity_requires_its_actual_channel_and_both_members(
    tmp_path, missing
):
    context, _, _ = families(tmp_path)
    canonical = operator_channel_id(context.context_id)
    communication = context.state.communication
    if missing == "channel":
        communication = communication.model_copy(
            update={
                "channels": tuple(
                    channel
                    for channel in communication.channels
                    if channel.definition.channel_id != canonical
                )
            }
        )
    else:
        endpoint = (
            run_by_id(context.state, context.run_id).responsible_endpoint_id
            if missing == "context"
            else dashboard_endpoint_id(context.context_id)
        )
        communication = communication.model_copy(
            update={
                "memberships": tuple(
                    member
                    for member in communication.memberships
                    if member.channel_id != canonical or member.endpoint_id != endpoint
                )
            }
        )
    assert context_operator_channel(communication, context.context_id) is None
