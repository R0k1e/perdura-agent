"""Native interaction contracts merged from the fixed-scope executor matrices.

Each call is one recorded call of running code on a stored Context.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.code_call_cards import (
    answer,
    answers,
    call_of,
    configure,
    fresh,
    interact,
    messages,
    posted,
    requests,
    require,
    response,
)
from helpers.code_call_operations import (
    CodeCallContext,
    CodeCallProviderContext,
    open_code_call_context,
    open_code_call_context_in_mode,
    run_interaction,
)
from helpers.held_code_call import NoIMSessions
from helpers.held_contexts import HeldContext
from helpers.interaction_support import RejectingInteractionSupport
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
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    ChooseManyResponse,
    ChooseOneResponse,
    CollectInputResponse,
    CollectSecretResponse,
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
from perdura.kernel.communication.channel_rows import is_member, operator_channel
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants, bind_approval_grants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import (
    CHANNEL,
    ENDPOINT,
    MEMBERSHIP,
    context_of,
    context_record,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    OccurredAt,
)

pytestmark = pytest.mark.anyio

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


class _Polled:
    """Wakes a waiting call, which then reads the rows again."""

    def __init__(self) -> None:
        self._waiting = asyncio.Event()

    async def receive(self) -> LogPosition:
        self._waiting.set()
        await asyncio.sleep(0.01)
        return LogPosition(1)

    async def aclose(self) -> None:
        pass

    async def entered(self, reading: asyncio.Task[object]) -> None:
        """Return once this read waits; it must not have returned."""

        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await self._waiting.wait()
        assert not reading.done()


class _NeverWaits:
    async def receive(self) -> LogPosition:
        raise AssertionError("Reading the state of a card waits for nothing")

    async def aclose(self) -> None:
        pass


_REPLIES = {
    InteractionOperation.COLLECT_INPUT: CollectInputResponse(
        intent=InteractionIntent.COLLECT_INPUT,
        answers=(InputAnswer(field_key="name", value="Avery"),),
    ),
    InteractionOperation.REQUEST_CONFIRMATION: ConfirmationResponse(
        intent=InteractionIntent.CONFIRMATION, confirmed=True
    ),
    InteractionOperation.COLLECT_SECRET: CollectSecretResponse(
        intent=InteractionIntent.COLLECT_SECRET, rejected=True
    ),
    InteractionOperation.CHOOSE_ONE: ChooseOneResponse(
        intent=InteractionIntent.CHOOSE_ONE, selected_value="one"
    ),
    InteractionOperation.CHOOSE_MANY: ChooseManyResponse(
        intent=InteractionIntent.CHOOSE_MANY, selected_values=("one",)
    ),
}


def permission(requirement=FIRST):
    return PermissionRequest(
        requirements=(requirement,), reason="Requested release"
    ).model_dump(mode="json")


async def ask(context: CodeCallContext, *permissions):
    return await interact(
        context,
        InteractionOperation.REQUEST_APPROVAL,
        {
            "channel_id": str(operator_channel_id(context.context_id)),
            "permissions": list(permissions),
        },
    )


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


class _Sandbox:
    def __init__(self, context: CodeCallContext):
        self.context = context
        self.dispatcher = VFSDispatcher()
        self.dispatcher.register_kernel_ops(
            tuple(PrimitiveExecutionProvider().ops()),
            owner=contribution_owner_chain(context_lineage=(context.context_id,))[0],
        )

    async def sys_call(self, name: str, arguments: JsonObject):
        executor = await call_of(self.context, name, arguments)
        request = SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        )
        result = await self.dispatcher.dispatch(
            request, CodeCallProviderContext(executor, request)
        )
        return result.value


async def test_concrete_channel_helpers_cross_the_composed_provider_boundary(context):
    sandbox = _Sandbox(context)
    channel = operator_channel_id(context.context_id)
    set_sandbox_ctx(sandbox)
    try:
        message = await send_to_channel(channel, "Native public crossing")
        page = await read_channel_messages(channel, limit=10)
    finally:
        set_sandbox_ctx(None)
    assert message.message_id == (await messages(context))[-1].message_id
    assert page["messages"][0]["data"]["text"] == "Native public crossing"
    assert len(context.commands) == 1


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
    context, operation, arguments, expected
):
    descriptor = await interact(
        context,
        operation,
        {"channel_id": str(operator_channel_id(context.context_id)), **arguments},
    )
    card = await posted(context, descriptor["request_message_id"])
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
    assert card.content.request.model_dump(mode="json") == expected
    assert descriptor == {
        "request_message_id": card.message_id,
        "interaction_intent": expected["intent"],
    }
    assert len(context.commands) == 1
    before = await messages(context)
    context.subscribe = lambda context_id: _NeverWaits()
    lifecycle = await interact(context, InteractionOperation.STATE, descriptor)
    assert lifecycle["state"] == "awaiting_response"
    assert await interact(context, InteractionOperation.STATE, descriptor) == lifecycle
    # A read waits for the answer. A cancelled wait leaves the card open.
    polled = _Polled()
    context.subscribe = lambda context_id: polled
    reading = asyncio.create_task(
        interact(context, InteractionOperation.GET, descriptor)
    )
    await polled.entered(reading)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    assert await interact(context, InteractionOperation.STATE, descriptor) == lifecycle
    assert await messages(context) == before
    assert await response(context, descriptor["request_message_id"]) is None
    polled = _Polled()
    reading = asyncio.create_task(
        interact(context, InteractionOperation.GET, descriptor)
    )
    await polled.entered(reading)
    reply = _REPLIES[operation]
    answered = await answer(context, descriptor["request_message_id"], reply)
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        read = await reading
    assert read["message_id"] == answered


@pytest.mark.parametrize("confirmed", [True, False])
async def test_confirmation_get_preserves_the_typed_boolean_decision(
    context, confirmed
):
    await typed_answer(
        context,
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
    context, operation, response, expected
):
    await typed_answer(
        context,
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


async def test_input_get_projects_values_without_writing(context):
    await typed_answer(
        context,
        InteractionOperation.COLLECT_INPUT,
        {"title": "Details", "fields": [{"key": "name", "label": "Name"}]},
        CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(InputAnswer(field_key="name", value="Avery"),),
        ),
        {"values": {"name": "Avery"}},
    )


async def typed_answer(context, operation, arguments, response, expected):
    channel = str(operator_channel_id(context.context_id))
    descriptor = await interact(
        context, operation, {"channel_id": channel, **arguments}
    )
    answered = await answer(context, descriptor["request_message_id"], response)
    before = await messages(context)
    result = await interact(context, InteractionOperation.GET, descriptor)
    assert {key: result[key] for key in expected} == expected
    assert result["message_id"] == answered
    assert await messages(context) == before


@pytest.mark.parametrize(
    "arguments",
    [
        {"request_message_id": "missing", "interaction_intent": "approval"},
        {"request_message_id": "", "interaction_intent": "approval"},
        {"request_message_id": "missing", "interaction_intent": "unknown"},
    ],
)
async def test_invalid_descriptor_has_one_error_domain_and_invalid_state(
    context, arguments
):
    before = await messages(context)
    with pytest.raises(InteractionHandleError):
        await interact(context, InteractionOperation.GET, arguments)
    assert await interact(context, InteractionOperation.STATE, arguments) == {
        "state": "invalid"
    }
    assert context.commands == []
    assert await messages(context) == before


async def test_intent_mismatch_is_invalid_without_mutating_communication(context):
    descriptor = await interact(
        context,
        InteractionOperation.COLLECT_INPUT,
        {
            "channel_id": str(operator_channel_id(context.context_id)),
            "title": "Details",
            "fields": [{"key": "name", "label": "Name"}],
        },
    )
    bad = {**descriptor, "interaction_intent": "approval"}
    before = len(context.commands)
    with pytest.raises(InteractionHandleError):
        await interact(context, InteractionOperation.GET, bad)
    assert await interact(context, InteractionOperation.STATE, bad) == {
        "state": "invalid"
    }
    assert len(context.commands) == before


@pytest.mark.parametrize("mode", tuple(RunInteractionMode))
async def test_confirmation_mint_obeys_interaction_mode_and_choices_require_a_user(
    tmp_path, mode
):
    context = await open_code_call_context_in_mode(tmp_path, mode)
    try:
        channel = str(operator_channel_id(context.context_id))
        descriptor = await interact(
            context,
            InteractionOperation.REQUEST_CONFIRMATION,
            {"channel_id": channel, "title": "Continue?"},
        )
        answered = await response(context, descriptor["request_message_id"])
        if mode is RunInteractionMode.INTERACTIVE:
            assert answered is None
        else:
            assert answered.content.response.confirmed is True
        choice = await interact(
            context,
            InteractionOperation.CHOOSE_ONE,
            {
                "channel_id": channel,
                "title": "Choose",
                "question": "Which?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
        )
        assert await response(context, choice["request_message_id"]) is None
    finally:
        await context.held.close()


async def test_approval_freezes_the_exact_object_and_level(context):
    descriptor = await ask(context, permission(OUT_A))
    request = (await requests(context))[descriptor["request_message_id"]]
    assert request.permissions == (
        PermissionRequest(requirements=(OUT_A,), reason="Requested release"),
    )
    assert request.goal_epoch == (
        await context.rows(lambda rows: context_of(rows).permission_goal_epoch)
    )


async def test_one_ask_deduplicates_and_wider_ask_only_mints_missing_permissions(
    context,
):
    first = await ask(context, permission(OUT_A), permission(OUT_A), permission(OUT_B))
    request = (await requests(context))[first["request_message_id"]]
    assert tuple(
        item for group in request.permissions for item in group.requirements
    ) == (OUT_A, OUT_B)
    before = await messages(context)
    again = await ask(context, permission(OUT_B), permission(OUT_A))
    assert again == first
    assert await messages(context) == before
    wider = await ask(context, permission(FIRST), permission(OUT_C))
    assert wider != first
    assert tuple(
        item
        for group in (await requests(context))[wider["request_message_id"]].permissions
        for item in group.requirements
    ) == (OUT_C,)
    assert len(await requests(context)) == 2


@pytest.mark.parametrize("stored", [False, True])
async def test_in_sandbox_objects_are_filtered_and_a_leaving_is_asked(context, stored):
    if stored:
        await configure(context, rule(context.context_id))
    descriptor = await ask(context, permission(), permission(OUT_A))
    pending = (await requests(context))[descriptor["request_message_id"]]
    assert tuple(
        item for group in pending.permissions for item in group.requirements
    ) == (OUT_A,)
    assert await answers(context) == []


async def test_never_refuses_a_leaving_without_a_card(context):
    context.approval = ApprovalPolicy.NEVER
    before = await messages(context)
    with pytest.raises(PermissionDeniedError):
        await ask(context, permission(), permission(OUT_A))
    assert context.commands == []
    assert await messages(context) == before
    assert await answers(context) == []


@pytest.mark.parametrize("permissions", [[], None, "tool"])
async def test_an_ask_that_lists_no_permission_is_refused(context, permissions):
    with pytest.raises(ValueError):
        await interact(
            context,
            InteractionOperation.REQUEST_APPROVAL,
            {
                "channel_id": str(operator_channel_id(context.context_id)),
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
    context, requirement, mode, approval, network, outcome
):
    context.sandbox, context.approval, context.network = mode, approval, network
    if outcome == "denied":
        with pytest.raises(PermissionDeniedError):
            await ask(context, permission(requirement))
        assert await requests(context) == {}
    elif outcome == "available":
        with pytest.raises(ValueError, match="already"):
            await ask(context, permission(requirement))
        assert await requests(context) == {}
    else:
        descriptor = await ask(context, permission(requirement))
        assert (await requests(context))[descriptor["request_message_id"]].permissions[
            0
        ].requirements == (requirement,)
    assert await answers(context) == []


async def test_a_stored_all_objects_rule_does_not_decide_sandbox_effects(context):
    broad = ObjectPermissionRule(
        id="operator-full",
        object=AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=context.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    await configure(context, broad)
    before = await messages(context)
    await require(context, FIRST, SECOND, reason="Use exact objects")
    assert await requests(context) == {}
    assert await messages(context) == before
    with pytest.raises(PermissionRequiredError):
        await require(context, OUT_A, reason="Leave the sandbox")
    assert len(await requests(context)) == 1


async def test_unrelated_advance_reuses_the_card_and_a_task_answer_authorizes_a_fresh_attempt(
    context,
):
    context.subscribe = lambda context_id: _Polled()
    executor = await call_of(context, "deployment.start")
    grants = HostApprovalGrants()
    epoch = await context.rows(lambda rows: context_of(rows).permission_goal_epoch)
    with bind_approval_grants(grants, str(context.context_id), epoch):
        waiter = asyncio.create_task(
            executor.require_permissions((OUT_A,), reason="Release")
        )
    request_id = None
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            cards = await requests(context)
            if cards:
                request_id = next(iter(cards))
                break
            if waiter.done():
                break
            await asyncio.sleep(0.01)
    assert request_id is not None
    assert not waiter.done()
    await interact(
        context,
        InteractionOperation.REQUEST_CONFIRMATION,
        {
            "channel_id": str(operator_channel_id(context.context_id)),
            "title": "Unrelated",
            "body": "Continue?",
        },
    )
    assert tuple(await requests(context)) == (request_id,)
    # The same call asks again. Each call of code waits on its own card.
    with pytest.raises(PermissionRequiredError) as refused:
        async with context.coordinator.hold():
            await executor.require_permissions((OUT_A,), reason="Release")
    assert refused.value.request_message_ids == (request_id,)
    await answer(
        context,
        request_id,
        ApprovalResponse(
            intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.TASK
        ),
    )
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await waiter
    record = await context.rows(context_record)
    assert record.declarations.permissions.rules == ()
    with bind_approval_grants(grants, str(context.context_id), epoch):
        async with context.coordinator.hold():
            await executor.require_permissions((OUT_A,), reason="Release")
    assert tuple(await requests(context)) == (request_id,)


async def test_one_recorded_approval_operation_names_one_atomic_card_in_commit_order(
    context,
):
    arguments = {
        "channel_id": str(operator_channel_id(context.context_id)),
        "permissions": [permission(FIRST), permission(OUT_A), permission(OUT_B)],
    }
    before = {item.message_id for item in await messages(context)}
    operation = InteractionOperation.REQUEST_APPROVAL
    executor = await call_of(context, operation.value, arguments)
    descriptor = await run_interaction(executor, operation, arguments)
    cards = tuple(
        item.message_id
        for item in await messages(context)
        if item.message_id not in before
        and isinstance(item.content, InteractionRequestContent)
    )
    assert len(cards) == 1
    assert executor.call.committed_message_ids == cards
    assert descriptor["request_message_id"] == cards[0]
    assert tuple(
        item
        for group in (await requests(context))[cards[0]].permissions
        for item in group.requirements
    ) == (OUT_A, OUT_B)
    reader_arguments = {
        "request_message_id": str(cards[0]),
        "interaction_intent": "approval",
    }
    state = InteractionOperation.STATE
    reader = await call_of(context, state.value, reader_arguments)
    await run_interaction(reader, state, reader_arguments)
    assert reader.call.committed_message_ids == ()


async def test_unsupported_exact_provider_route_refuses_before_request_commit(context):
    channel_id = operator_channel_id(context.context_id)
    endpoint_id = im_session_endpoint_id("feishu", "account", "room")
    owner = IMProfileOwner.instance()
    await context.held.happens(
        REGISTER_ENDPOINT,
        RegisterEndpoint(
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
            message_id=fresh("provider-endpoint"),
            occurred_at=OccurredAt(context.held.time),
        ),
    )
    await context.held.happens(
        ADD_MEMBER,
        AddChannelMember(
            channel_id=channel_id,
            endpoint_id=endpoint_id,
            message_id=fresh("provider-member"),
            occurred_at=OccurredAt(context.held.time),
        ),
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
    refusal = ValueError("Provider declines this interaction kind")
    support = RejectingInteractionSupport(refusal)
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name="account",
        account_identity=identity.principal,
        service_identity=identity.service,
    )
    await configure(
        context,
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
    )
    before = await messages(context)
    with pytest.raises(ValueError) as failure:
        await interact(
            context,
            InteractionOperation.CHOOSE_MANY,
            {
                "channel_id": str(channel_id),
                "title": "Select",
                "question": "Which?",
                "options": [
                    {"value": "one", "label": "One"},
                    {"value": "two", "label": "Two"},
                ],
            },
            im_admission=bound,
            interaction_support=support,
        )
    assert failure.value is refusal
    assert context.commands == []
    assert await messages(context) == before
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
    context, depth, local_none
):
    current = await context.rows(context_record)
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
    ancestry = Ancestry(tuple(nodes))
    live = ContextLivePermissions(context.context_id, ancestry)
    await require(
        context, FIRST, reason="Use inherited exact object", live_permissions=live
    )
    ancestry.approval = ApprovalPolicy.NEVER
    with pytest.raises(PermissionDeniedError):
        await require(
            context,
            OUT_A,
            reason="Leave despite an ancestor rule",
            live_permissions=live,
        )
    [explanation] = (await requests(context)).values()
    assert not explanation.waits_for_decision
    assert explanation.permissions[0].requirements == (OUT_A,)
    assert await answers(context) == []


@pytest.mark.parametrize(
    ("run_is_member", "user_is_member"), [(True, True), (True, False), (False, True)]
)
async def test_approval_uses_named_channel_and_requires_both_run_and_user_membership(
    context, run_is_member, user_is_member
):
    channel_id = ChannelId("selected-channel")
    await create_channel(context, channel_id, "Selected")
    endpoints = []
    if run_is_member:
        endpoints.append(context.inference.responsible_endpoint_id)
    if user_is_member:
        endpoints.append(dashboard_endpoint_id(context.context_id))
    for endpoint_id in endpoints:
        await add_member(context, channel_id, endpoint_id)
    before = await messages(context)
    arguments = {"channel_id": str(channel_id), "permissions": [permission(OUT_A)]}
    if run_is_member and user_is_member:
        result = await interact(
            context, InteractionOperation.REQUEST_APPROVAL, arguments
        )
        card = await posted(context, result["request_message_id"])
        assert card.channel_id == channel_id
        assert len(context.commands) == 1
    else:
        with pytest.raises(PermissionError):
            await interact(context, InteractionOperation.REQUEST_APPROVAL, arguments)
        assert context.commands == []
        assert await messages(context) == before


async def create_channel(context, channel_id: ChannelId, name: str) -> None:
    await context.held.happens(
        CREATE_CHANNEL,
        CreateChannel(
            channel=ChannelDefinition(channel_id=channel_id, name=ChannelName(name)),
            message_id=fresh("channel"),
            occurred_at=OccurredAt(context.held.time),
        ),
    )


async def add_member(context, channel_id: ChannelId, endpoint_id) -> None:
    await context.held.happens(
        ADD_MEMBER,
        AddChannelMember(
            channel_id=channel_id,
            endpoint_id=endpoint_id,
            message_id=fresh("member"),
            occurred_at=OccurredAt(context.held.time),
        ),
    )


async def test_named_channel_approval_keeps_the_next_default_operator_interaction_addressable(
    context,
):
    selected = ChannelId("external-discussion")
    user = dashboard_endpoint_id("other-user")
    await context.held.happens(
        REGISTER_ENDPOINT,
        RegisterEndpoint(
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
            message_id=fresh("other-reader"),
            occurred_at=OccurredAt(context.held.time),
        ),
    )
    await create_channel(context, selected, "Discussion")
    for endpoint in (context.inference.responsible_endpoint_id, user):
        await add_member(context, selected, endpoint)
    sandbox = _Sandbox(context)
    approval = await sandbox.sys_call(
        InteractionOperation.REQUEST_APPROVAL.value,
        {"channel_id": str(selected), "permissions": [permission(OUT_A)]},
    )
    assert (
        await posted(context, approval["request_message_id"])
    ).channel_id == selected
    # The ordinary operator reader can also read the selected Channel.
    assert await context.rows(
        lambda rows: is_member(
            rows, selected, dashboard_endpoint_id(context.context_id)
        )
    )
    default = await context.rows(
        lambda rows: operator_channel(rows, context.context_id)
    )
    assert default.definition.channel_id == operator_channel_id(context.context_id)
    confirmation = await sandbox.sys_call(
        InteractionOperation.REQUEST_CONFIRMATION.value,
        {
            "channel_id": str(default.definition.channel_id),
            "title": "Next operator request",
        },
    )
    assert (
        await posted(context, confirmation["request_message_id"])
    ).channel_id == operator_channel_id(context.context_id)
    assert await context.rows(lambda rows: is_member(rows, selected, user))


@pytest.mark.parametrize("missing", ["channel", "context", "operator"])
async def test_operator_identity_requires_its_actual_channel_and_both_members(
    context, missing
):
    canonical = operator_channel_id(context.context_id)
    dropped = {
        "context": context_endpoint_id(context.context_id),
        "operator": dashboard_endpoint_id(context.context_id),
    }.get(missing)
    record, endpoints, channels, members = await context.rows(
        lambda rows: (
            context_record(rows),
            rows.all(ENDPOINT),
            rows.all(CHANNEL),
            rows.all(MEMBERSHIP),
        )
    )
    kept = (
        *endpoints,
        *(
            channel
            for channel in channels
            if missing != "channel" or channel.definition.channel_id != canonical
        ),
        *(
            member
            for member in members
            if member.channel_id != canonical or member.endpoint_id != dropped
        ),
    )
    held = HeldContext(record)
    held.write(lambda tx: tx.put(*kept))
    assert held.ask(lambda rows: operator_channel(rows, context.context_id)) is None
