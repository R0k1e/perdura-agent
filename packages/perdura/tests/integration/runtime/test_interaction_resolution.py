"""Behavior of canonical interaction projection, parsing, response, resolution.

The application boundary (``InteractionUseCases`` / ``SecretInteractionUseCases``),
the public Channel Message projection, the provider ingress normalizer, the real
public HTTP application and the generated Remote SDK are the only surfaces used.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import httpx
import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, ContextStore
from helpers.conversation_rows import AGENT, CONVERSATION, PERSON, post
from helpers.http_app import create_test_http_app, http_app_token, open_test_http_client
from helpers.instance_rows import instance_rows, run_command
from helpers.instance_state import build_empty_instance_settings
from helpers.instance_with_entries import InstanceWithEntries
from helpers.lived_context import LivedContext, open_lived_context
from helpers.stored_cards import StoredCards
from helpers.stored_ingress import StoredIngress
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.channel import (
    ChannelInteractionRequestData,
    ChannelMessageView,
    ChannelTextMessageData,
)
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    IMAccountPermissionIdentity,
    IMEvent,
    IMRole,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChoiceOption,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputRequest,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationRequest,
    InputAnswer,
    InputField,
    InteractionIntent,
    InteractionRequest,
    InteractionResponse,
    SecretField,
    interaction_answer,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ConflictBoundaryError,
    MutationCallContext,
    ValidationBoundaryError,
)
from perdura.app.channel_views import message_views
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.interaction_use_cases import (
    InteractionUseCases,
    SecretInteractionUseCases,
)
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.public.interaction.responses import (
    InteractionReply,
    PlaintextSecretAnswer,
    SecretInteractionReply,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.communication.card_queries import (
    allowed_once_for_call,
    denied_card,
)
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    AddChannelMember,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    RESOLVE_INTERACTION,
    AdmitPermissionApproval,
    ResolveInteraction,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunOutcome
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import (
    MESSAGE,
    OPERATION,
    PERMISSION_RULE,
    ContextTransaction,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.task_grants import refusal_stands
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import InteractionReply as SdkInteractionReply
from perdura.sdk.errors import RemoteProblem
from pydantic import ValidationError
from returns.result import Failure, Success

_CONTEXT = CONTEXT
_CHANNEL = CONVERSATION
# The Run that asked a card of a released version; new cards name none.
_RELEASED_RUN = RunId("released-run")
_APPROVAL_REQUEST_ID = MessageId("approval-request")
_INPUT_REQUEST_ID = MessageId("input-request")
_SECRET_REQUEST_ID = MessageId("secret-request")
_CONFIRMATION_REQUEST_ID = MessageId("confirmation-request")
_TEXT_MESSAGE_ID = MessageId("plain-text")

_APPROVAL = ApprovalRequest(
    intent=InteractionIntent.APPROVAL,
    title="Approve shell access",
    permissions=(
        PermissionRequest(
            requirements=(
                PermissionRequirement(
                    object=ExecutionEnvironmentPermissionObject(
                        instance_id=InstanceId("local"),
                        context_id=_CONTEXT,
                        boundary=ExecutionEnvironmentBoundary.SANDBOX,
                        principal_identity="shell",
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            reason="release window is open",
        ),
    ),
    goal_epoch=0,
)
_FOLDER = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/reports")
# A write outside the sandbox: nothing allows it until a person does.
_LEAVING = ApprovalRequest(
    intent=InteractionIntent.APPROVAL,
    title="Approve writing reports",
    permissions=(
        PermissionRequest(
            requirements=(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        instance_id=InstanceId("local"),
                        namespace=FilesystemNamespace.HOST,
                        owner_context_id=None,
                        path=_FOLDER.target,
                        extent=FilesystemObjectExtent.DIRECTORY,
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            reason="the report is due",
        ),
    ),
    always_allow=(_FOLDER,),
    goal_epoch=0,
)
_CONFIRMATION = ConfirmationRequest(
    intent=InteractionIntent.CONFIRMATION,
    title="Confirm access",
    body="Grant read access to /home?",
)
_COLLECT_INPUT = CollectInputRequest(
    intent=InteractionIntent.COLLECT_INPUT,
    title="Release notes",
    body="Describe the release",
    fields=(
        InputField(key="summary", label="Summary", default="first release"),
        InputField(key="notes", label="Notes", required=False, multiline=True),
    ),
)
_COLLECT_SECRET = CollectSecretRequest(
    intent=InteractionIntent.COLLECT_SECRET,
    title="Credentials",
    body="Provide credentials",
    fields=(
        SecretField(key="username", label="Username"),
        SecretField(key="password", label="Password"),
    ),
)
_CHOOSE_MANY = ChooseManyRequest(
    intent=InteractionIntent.CHOOSE_MANY,
    title="Targets",
    body="Pick deployment targets",
    question="Which targets?",
    options=(
        ChoiceOption(value="eu", label="Europe"),
        ChoiceOption(value="us", label="United States"),
        ChoiceOption(value="ap", label="Asia Pacific"),
    ),
)
_CHOOSE_ONE = ChooseOneRequest(
    intent=InteractionIntent.CHOOSE_ONE,
    title="Drink",
    body="Pick a drink",
    question="Which drink?",
    options=(
        ChoiceOption(value="tea", label="Tea"),
        ChoiceOption(value="coffee", label="Coffee"),
    ),
)
_CHOOSE_ONE_REQUEST_ID = MessageId("choose-one-request")
_CHOOSE_MANY_REQUEST_ID = MessageId("choose-many-request")


async def _opened(folder: Path) -> tuple[StoredCards, LivedContext]:
    """An Agent that was just opened, with its own conversation."""

    context = await open_lived_context(folder / "context.db")
    return StoredCards({_CONTEXT: context}), context


async def _says(context: LivedContext, claim: CodeRunClaim) -> None:
    await context.happens(
        POST_MESSAGE,
        post(
            str(_TEXT_MESSAGE_ID),
            sender=AGENT,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            code_run_id=claim.code_run_id,
        ),
    )


def _card_content(
    request: InteractionRequest,
) -> InteractionRequestContent:
    return InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=_CONTEXT,
        run_id=None,
        request=request,
    )


async def _asks(
    context: LivedContext,
    name: MessageId,
    request: InteractionRequest,
    *,
    run_id: RunId | None = None,
) -> None:
    """The Agent posts one card that no call waits on.

    No Command makes a card of a released Run, so its Run is written on the row.
    """

    await context.happens(
        POST_MESSAGE,
        post(str(name), sender=AGENT, content=_card_content(request)),
    )
    if run_id is None:
        return

    def of_a_run(tx: ContextTransaction) -> None:
        card = tx.get(MESSAGE, str(name))
        content = card.content.model_copy(update={"run_id": run_id})
        tx.put(card.model_copy(update={"content": content}))

    await context.store.step(of_a_run)


async def _code_asks(
    context: LivedContext, request: ApprovalRequest = _APPROVAL
) -> tuple[CodeRunClaim, OperationId]:
    """Running code makes a call that waits for the approval it asks for."""

    claim = await context.runs("asking")
    call = await context.calls(
        claim, "account.read", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    await context.happens(
        ADMIT_PERMISSION_APPROVAL,
        AdmitPermissionApproval(
            context_id=_CONTEXT,
            post=post(
                str(_APPROVAL_REQUEST_ID),
                sender=AGENT,
                content=_card_content(request),
                code_run_id=claim.code_run_id,
            ),
            operation_id=call.operation_id,
            authorization_message_id=MessageId("approval-wait"),
        ),
    )
    return claim, call.operation_id


async def _now(context: LivedContext) -> ContextNow:
    return await context.store.read(context_now)


async def _recorded(
    context: LivedContext, request_id: MessageId
) -> InteractionResponseContent | None:
    answer = await context.store.read(lambda rows: response_to(rows, request_id))
    if answer is None:
        return None
    assert isinstance(answer.content, InteractionResponseContent)
    return answer.content


async def _response_count(context: LivedContext) -> int:
    return await context.store.read(
        lambda rows: sum(
            isinstance(message.content, InteractionResponseContent)
            for message in rows.all(MESSAGE)
        )
    )


class _IngressSessions:
    def __init__(self) -> None:
        self.registered: list[GatewaySession] = []

    async def register(
        self, session: GatewaySession, *, operation_id: OperationId
    ) -> None:
        self.registered.append(session)


class _Ingress(StoredIngress):
    """Settings changes commit on the Instance's rows."""

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        self.state, facts = run_command(self.state, command.data)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=tuple(fact.meta.id for fact in facts),
        )


async def _provider_approval(
    folder: Path,
    decision: ApprovalDecision,
    *,
    endpoint_owner: ContextId = _CONTEXT,
    later_goal: bool = False,
    request: ApprovalRequest = _APPROVAL,
):
    """A card asked in an Agent that a chat also talks to, and one press there."""

    _cards, context = await _opened(folder)
    if later_goal:
        # Closing and reopening the Agent begins another goal.
        await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL)
        await context.closes()
        await context.reopens()
    else:
        await _code_asks(context, request)
    owner = IMProfileOwner.context(_CONTEXT)
    identity = IMAccountPermissionIdentity(
        principal="approval-bot", service="https://open.feishu.cn"
    )
    account = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=owner,
        platform="feishu",
        profile_name="main",
        account_identity=identity.principal,
        service_identity=identity.service,
    )
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "feishu", "main"),
        owner=owner,
        platform="feishu",
        connection_name="main",
    )
    endpoint_id = im_session_endpoint_id("feishu", "main", "approval-chat")
    await context.happens(
        REGISTER_ENDPOINT,
        RegisterEndpoint(
            endpoint=CommunicationEndpoint(
                endpoint_id=endpoint_id,
                descriptor=ImEndpointDescriptor(
                    kind=EndpointKind.IM,
                    platform="feishu",
                    connection="main",
                    session="approval-chat",
                    name="Approval conversation",
                    owner_context_id=endpoint_owner,
                    profile_id=profile.profile_id,
                    profile_owner=profile.owner,
                    setup_account=account,
                ),
            ),
            message_id=MessageId("chat-registered"),
            occurred_at=OccurredAt(context.time),
        ),
    )
    await context.happens(
        ADD_MEMBER,
        AddChannelMember(
            channel_id=_CHANNEL,
            endpoint_id=endpoint_id,
            message_id=MessageId("chat-joined"),
            occurred_at=OccurredAt(context.time),
        ),
    )
    event = IMEvent(
        chat_id="approval-chat",
        sender_id="feishu-user",
        sender_name="Operator",
        text="",
        event_id="approval-click",
        source_account_identity=identity,
        raw={
            "interaction_kind": "interaction_response",
            "request_message_id": str(_APPROVAL_REQUEST_ID),
            "response": {"intent": "approval", "decision": decision.value},
        },
    )
    ingress = _Ingress(
        instance_rows(settings=build_empty_instance_settings()), {_CONTEXT: context}
    )
    service = CommunicationIngressService(
        ingress,
        sessions=_IngressSessions(),
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(ingress),
    )
    return context, service, profile, event, ingress


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
async def test_provider_approval_uses_the_canonical_local_rule_writer(
    tmp_path: Path, decision
):
    context, service, profile, event, ingress = await _provider_approval(
        tmp_path, decision, request=_LEAVING
    )
    ((call,),) = (await context.store.read(lambda rows: rows.all(OPERATION)),)
    requirements = _LEAVING.permissions[0].requirements

    async def asked_by_a_call(granted: tuple[AlwaysAllowEntry, ...] = ()):
        """What a call for the same write still asks a person."""

        record = (await _now(context)).record
        return resolve_context_permissions(
            ContextLineage(
                nodes=(record,), always_allow=ingress.state.settings.always_allow
            ),
            requirements,
            goal_epoch=record.permission_goal_epoch,
            granted=granted,
        )

    assert (await asked_by_a_call()).missing == requirements

    result = await service.ingest_provider_event(profile, event)

    assert result is not None and result.route_count == 1
    assert await _recorded(context, _APPROVAL_REQUEST_ID) is not None
    assert await context.store.read(lambda rows: rows.all(PERMISSION_RULE)) == ()
    once = await context.store.read(
        lambda rows: allowed_once_for_call(rows, call.operation_id)
    )
    if decision is ApprovalDecision.APPROVE:
        # This call may write; nothing is kept, so the next one asks again.
        assert once == (_FOLDER,)
        assert (await asked_by_a_call(once)).permits_effect
        assert (await asked_by_a_call()).missing == requirements
        assert ingress.state.settings.always_allow == ()
        assert ingress.instance_commands == []
    else:
        assert ingress.state.settings.always_allow == (_FOLDER,)
        assert len(ingress.instance_commands) == 1
        again = await asked_by_a_call()
        assert again.permits_effect and again.missing == ()

    held = await context.store.everything(), ingress.state.settings.always_allow
    changes = len(ingress.instance_commands)
    replayed = await service.ingest_provider_event(profile, event)
    assert replayed is not None and replayed.route_count == 1
    assert (
        await context.store.everything(),
        ingress.state.settings.always_allow,
    ) == held
    assert len(ingress.instance_commands) == changes


async def test_provider_decline_preserves_the_answer_without_a_permission_grant(
    tmp_path: Path,
):
    context, service, profile, event, _ = await _provider_approval(
        tmp_path, ApprovalDecision.DENY
    )
    before = (await _now(context)).record.declarations.permissions
    await service.ingest_provider_event(profile, event)
    assert await _recorded(context, _APPROVAL_REQUEST_ID) is not None
    record = (await _now(context)).record
    assert record.declarations.permissions == before
    requirement = _APPROVAL.permissions[0].requirements[0]
    assert (
        await context.store.read(
            lambda rows: denied_card(
                rows,
                requirement,
                goal_epoch=record.permission_goal_epoch,
                stands=partial(refusal_stands, rows),
            )
        )
        is not None
    )


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
@pytest.mark.parametrize("refusal", ("wrong_owner", "later_goal"))
async def test_provider_approval_cannot_authorize_another_owner_or_goal(
    tmp_path: Path, decision, refusal
):
    owner = ContextId("another-owner") if refusal == "wrong_owner" else _CONTEXT
    context, service, profile, event, _ = await _provider_approval(
        tmp_path,
        decision,
        endpoint_owner=owner,
        later_goal=refusal == "later_goal",
    )
    before = await context.store.everything()
    with pytest.raises(InboundEventRefused):
        await service.ingest_provider_event(profile, event)
    assert await context.store.everything() == before


async def test_an_agent_event_cannot_answer_the_operator_approval(tmp_path: Path):
    context, service, profile, event, _ = await _provider_approval(
        tmp_path, ApprovalDecision.APPROVE
    )
    before = await context.store.everything()
    assert (
        await service.ingest_provider_event(
            profile, event.model_copy(update={"role": IMRole.AGENT})
        )
        is None
    )
    assert await context.store.everything() == before


async def test_ordinary_approval_shaped_text_cannot_grant_permissions(tmp_path: Path):
    context, service, profile, event, _ = await _provider_approval(
        tmp_path, ApprovalDecision.APPROVE
    )
    await service.ingest_provider_event(
        profile, event.model_copy(update={"text": "approve", "raw": {}})
    )
    assert await _recorded(context, _APPROVAL_REQUEST_ID) is None
    assert (await _now(context)).record.declarations.permissions.rules == ()


class _UnusedSettingsConfig:
    @property
    def storage(self) -> object:
        raise AssertionError("interaction secrets never read the settings storage")

    def provider_options_catalog(self) -> object:
        raise AssertionError("interaction secrets never read the provider catalog")


def _mutation_context(idempotency_key: str) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId("residual-interaction"),
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )


def _secret_use_cases(
    tmp_path: Path, runtime: StoredCards
) -> SecretInteractionUseCases:
    return SecretInteractionUseCases(
        runtime,
        SettingsUseCases(
            SecretOperationBackend(
                LocalSecretBackend(tmp_path / "secrets.json"),
            ),
            _UnusedSettingsConfig(),
        ),
    )


def _approval_reply(decision: ApprovalDecision, comment: str = "") -> InteractionReply:
    return InteractionReply(
        channel_id=str(_CHANNEL),
        reply_to_message_id=str(_APPROVAL_REQUEST_ID),
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=decision,
            comment=comment,
        ),
    )


def _answers(cards: StoredCards) -> list[Command]:
    """The answers submitted; each is followed by its reader's read-cursor advance."""
    return [
        command
        for _context_id, command in cards.submitted
        if command.name == RESOLVE_INTERACTION
    ]


def _resolved_interaction(cards: StoredCards, index: int) -> ResolveInteraction:
    return ResolveInteraction.model_validate(_answers(cards)[index].data)


async def _view(context: LivedContext, message_id: MessageId) -> ChannelMessageView:
    return await context.store.read(
        lambda rows: message_views(rows, (rows.get(MESSAGE, str(message_id)),))[0]
    )


async def _respond(cards: StoredCards, reply: InteractionReply, key: str):
    return await InteractionUseCases(
        cards,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(InstanceWithEntries()),
    ).respond(_CONTEXT, reply, call_context=_mutation_context(key))


# --- RESIDUAL-INTERACTION-RESOLUTION-001 -----------------------------------


async def test_response_identity_is_derived_from_canonical_state_only(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _code_asks(context)

    result = await _respond(
        cards, _approval_reply(ApprovalDecision.APPROVE), "approval-1"
    )

    assert isinstance(result, Success), result.failure().problem.message
    assert (result.unwrap().context_id, result.unwrap().run_id) == (_CONTEXT, None)
    committed = _resolved_interaction(cards, 0)
    assert committed.context_id == _CONTEXT
    assert committed.run_id is None
    assert committed.channel_id == _CHANNEL
    assert committed.request_message_id == _APPROVAL_REQUEST_ID
    assert committed.sender_endpoint_id == PERSON
    with pytest.raises(ValidationError):
        InteractionReply.model_validate(
            {
                "channel_id": str(_CHANNEL),
                "reply_to_message_id": str(_APPROVAL_REQUEST_ID),
                "context_id": "context-supplied-by-caller",
                "run_id": "run-supplied-by-caller",
                "response": {"intent": "approval", "decision": "approve"},
            }
        )


async def test_approval_and_form_values_commit_one_typed_response_each(
    tmp_path: Path,
) -> None:
    (tmp_path / "approval").mkdir()
    (tmp_path / "form").mkdir()
    approval_cards, approval_context = await _opened(tmp_path / "approval")
    await _code_asks(approval_context)
    form_cards, form_context = await _opened(tmp_path / "form")
    await _asks(form_context, _INPUT_REQUEST_ID, _COLLECT_INPUT)

    approval_result = await _respond(
        approval_cards,
        _approval_reply(ApprovalDecision.ALWAYS, "ship it"),
        "approval-2",
    )
    form_result = await _respond(
        form_cards,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_INPUT_REQUEST_ID),
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(
                    InputAnswer(field_key="summary", value="first release"),
                    InputAnswer(field_key="notes", value="no migrations"),
                ),
            ),
        ),
        "form-1",
    )

    assert isinstance(approval_result, Success)
    assert isinstance(form_result, Success)
    assert await _response_count(approval_context) == 1
    assert await _response_count(form_context) == 1
    approved = await _recorded(approval_context, _APPROVAL_REQUEST_ID)
    assert approved is not None and approved.response == ApprovalResponse(
        intent=InteractionIntent.APPROVAL,
        decision=ApprovalDecision.ALWAYS,
        comment="ship it",
    )
    filled = await _recorded(form_context, _INPUT_REQUEST_ID)
    assert filled is not None
    assert isinstance(filled.response, CollectInputResponse)
    assert approval_result.unwrap().decision == ApprovalDecision.ALWAYS.value
    assert form_result.unwrap().count == 2


async def test_secret_answers_never_expose_plaintext_in_channel_projections(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _asks(context, _SECRET_REQUEST_ID, _COLLECT_SECRET)

    result = await _secret_use_cases(tmp_path, cards).respond(
        _CONTEXT,
        SecretInteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_SECRET_REQUEST_ID),
            scope=OwnerScopeKind.CONTEXT,
            answers=(
                PlaintextSecretAnswer(field_key="username", value="alice"),
                PlaintextSecretAnswer(field_key="password", value="sup3r-s3cret"),
            ),
        ),
        call_context=_mutation_context("secret-1"),
    )
    assert isinstance(result, Success)
    resolved = _resolved_interaction(cards, 0)
    content = await _recorded(context, _SECRET_REQUEST_ID)
    assert content is not None
    response = content.response
    assert isinstance(response, CollectSecretResponse)
    assert tuple(answer.field_key for answer in response.answers) == (
        "username",
        "password",
    )
    assert resolved.secret_bindings
    assert response.scope is OwnerScopeKind.CONTEXT
    projection = await _view(context, resolved.response_message_id)
    rendered = projection.model_dump_json()
    _value_to_redact_1 = "sup3r-s3cret"
    assert _value_to_redact_1 not in rendered
    _value_to_redact_2 = "alice"
    assert _value_to_redact_2 not in rendered


def test_dashboard_secret_reply_requires_explicit_scope() -> None:
    with pytest.raises(ValidationError, match="scope"):
        SecretInteractionReply.model_validate(
            {
                "channel_id": str(_CHANNEL),
                "reply_to_message_id": str(_SECRET_REQUEST_ID),
                "answers": [
                    {"field_key": "username", "value": "alice"},
                ],
            }
        )


async def _asker_state(context: LivedContext):
    """What the Context holds of the code that asked, and of its calls."""

    held = await context.store.everything()
    return {
        name: rows
        for name, rows in held.items()
        if "code_run" in name or "operation" in name or "inference" in name
    }


@pytest.mark.parametrize("unresolvable", ("already-resolved", "missing-owner"))
async def test_unresolvable_interaction_requests_conflict_without_continuation(
    tmp_path: Path, unresolvable: str
) -> None:
    cards, context = await _opened(tmp_path)
    if unresolvable == "missing-owner":
        await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL, run_id=_RELEASED_RUN)
    else:
        await _code_asks(context)
        first = await _respond(
            cards, _approval_reply(ApprovalDecision.APPROVE), "first-answer"
        )
        assert isinstance(first, Success), first
    before = await context.store.everything()
    submitted = list(cards.submitted)

    result = await _respond(
        cards, _approval_reply(ApprovalDecision.APPROVE), "conflict-1"
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ConflictBoundaryError)
    assert cards.submitted == submitted
    assert await context.store.everything() == before


@pytest.mark.parametrize("asker", ["succeeded", "cancelled", "released"])
async def test_recorded_request_remains_answerable_without_changing_its_run_phase(
    tmp_path: Path, asker: str
) -> None:
    cards, context = await _opened(tmp_path)
    await _ended_asker(context, asker)
    before = await _asker_state(context)
    # A denial records the person's answer; it grants nothing to a finished task.
    reply = _approval_reply(ApprovalDecision.DENY)

    first = await _respond(cards, reply, "late-recorded-request")
    retry = await _respond(cards, reply, "late-recorded-request")

    assert isinstance(first, Success), first
    assert retry == first
    assert await _response_count(context) == 1
    assert await _asker_state(context) == before


async def _ended_asker(context: LivedContext, asker: str) -> None:
    """An approval card whose asker is no longer current."""

    if asker == "released":
        await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL, run_id=_RELEASED_RUN)
        return
    claim, identity = await _code_asks(context)
    call = await context.call(identity)
    if asker == "succeeded":
        # A call that waits for a card cannot succeed; its code goes on and does.
        await context.breaks(call, OperationOutcome.FAILED)
        await context.ends(claim)
    else:
        await context.breaks(call, OperationOutcome.CANCELLED)
        await context.ends(claim, outcome=CodeRunOutcome.CANCELLED)


@pytest.mark.parametrize("asker", ["succeeded", "cancelled", "released"])
async def test_an_approval_of_a_task_that_is_no_longer_current_conflicts(
    tmp_path: Path, asker: str
) -> None:
    cards, context = await _opened(tmp_path)
    await _ended_asker(context, asker)
    before = await context.store.everything()

    result = await _respond(
        cards, _approval_reply(ApprovalDecision.APPROVE), "approve-stale-task"
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ConflictBoundaryError)
    assert cards.submitted == []
    assert await context.store.everything() == before


async def test_repeated_submission_keeps_one_committed_response_identity(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _code_asks(context)
    reply = _approval_reply(ApprovalDecision.APPROVE)

    first = await _respond(cards, reply, "idempotent-1")
    second = await _respond(cards, reply, "idempotent-1")
    expected_message_id = derive_message_id(
        derive_ingress_command_id(IdempotencyKey("idempotent-1"), RESOLVE_INTERACTION),
        0,
    )

    assert isinstance(first, Success)
    assert first.unwrap().message_id == expected_message_id
    assert isinstance(second, Success), second
    assert second.unwrap().message_id == expected_message_id
    assert await _response_count(context) == 1


async def _restarted(
    folder: Path, cards: StoredCards
) -> tuple[StoredCards, LivedContext]:
    """The store is closed and opened again, as after a Host restart."""

    await cards.aclose()
    log = await SQLiteMessageLog.open(
        folder / "context.db",
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT)),
    )
    context = LivedContext(ContextStore(log, _CONTEXT))
    return StoredCards({_CONTEXT: context}), context


@pytest.mark.parametrize("card", ("approval", "question"))
async def test_an_open_card_is_answered_once_after_a_restart(
    tmp_path: Path, card: str
) -> None:
    cards, context = await _opened(tmp_path)
    if card == "approval":
        await _code_asks(context, _LEAVING)
        request_id = _APPROVAL_REQUEST_ID
        reply = _approval_reply(ApprovalDecision.APPROVE)
    else:
        await _asks(context, _CHOOSE_ONE_REQUEST_ID, _CHOOSE_ONE)
        request_id = _CHOOSE_ONE_REQUEST_ID
        reply = _choice_reply(
            request_id, {"intent": "choose_one", "selected_value": "tea"}
        )
    cards, context = await _restarted(tmp_path, cards)

    first = await _respond(cards, reply, "after-restart")

    assert isinstance(first, Success), first
    answered = await context.store.everything()
    repeated = await _respond(cards, reply, "after-restart")
    another = await _respond(cards, reply, "another-answer")
    assert repeated == first
    assert isinstance(another, Failure)
    assert isinstance(another.failure(), ConflictBoundaryError)
    assert await context.store.everything() == answered
    assert await _response_count(context) == 1
    assert await _recorded(context, request_id) is not None
    await cards.aclose()


# --- RESIDUAL-INTERACTION-TEXT-001 -----------------------------------------


def _provider_profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id="profile-residual",
        owner=IMProfileOwner.context(_CONTEXT),
        platform="dashboard",
        connection_name="default",
    )


def _interaction_event(request_message_id: str, response: dict[str, object]) -> IMEvent:
    return IMEvent(
        event_id=f"event-{request_message_id}",
        chat_id="chat-residual",
        sender_id="dashboard-user",
        sender_name="Dashboard User",
        text="",
        raw={
            "interaction_kind": "interaction_response",
            "request_message_id": request_message_id,
            "response": response,
        },
    )


def _parsed_response(
    request_message_id: str,
    response: dict[str, object],
) -> InteractionResponse:
    envelope = normalize_im_event(
        _provider_profile(),
        _interaction_event(request_message_id, response),
        occurred_at=OccurredAt(30.0),
    )
    content = envelope.content
    assert isinstance(content, InteractionResponseContent)
    return content.response


def test_parsed_approval_reply_preserves_decision_and_optional_comment() -> None:
    with_comment = _parsed_response(
        str(_APPROVAL_REQUEST_ID),
        {"intent": "approval", "decision": "deny", "comment": "not yet"},
    )
    without_comment = _parsed_response(
        str(_APPROVAL_REQUEST_ID),
        {"intent": "approval", "decision": "always"},
    )

    assert with_comment == ApprovalResponse(
        intent=InteractionIntent.APPROVAL,
        decision=ApprovalDecision.DENY,
        comment="not yet",
    )
    assert without_comment == ApprovalResponse(
        intent=InteractionIntent.APPROVAL,
        decision=ApprovalDecision.ALWAYS,
        comment="",
    )


def test_parsed_choose_many_keeps_option_order_and_isolates_the_custom_value() -> None:
    declared = tuple(option.value for option in _CHOOSE_MANY.options)
    parsed = _parsed_response(
        "choose-many-request",
        {
            "intent": "choose_many",
            "selected_values": ["eu", "ap"],
            "custom_text": "sa",
        },
    )

    assert isinstance(parsed, ChooseManyResponse)
    assert parsed.selected_values == ("eu", "ap")
    assert (
        tuple(value for value in declared if value in parsed.selected_values)
        == parsed.selected_values
    )
    assert parsed.custom_text == "sa"
    assert parsed.custom_text not in parsed.selected_values
    with pytest.raises(ValidationError, match="unique"):
        ChooseManyResponse(
            intent=InteractionIntent.CHOOSE_MANY,
            selected_values=("eu", "eu"),
        )


def test_text_typed_on_a_provider_card_parses_as_an_answer_with_no_selection() -> None:
    parsed = _parsed_response(
        str(_CHOOSE_ONE_REQUEST_ID),
        {"intent": "choose_one", "custom_text": "Oat milk"},
    )

    assert isinstance(parsed, ChooseOneResponse)
    assert parsed.selected_value is None
    assert parsed.custom_text == "Oat milk"


def _choice_reply(
    request_message_id: MessageId, response: dict[str, object]
) -> InteractionReply:
    return InteractionReply.model_validate(
        {
            "channel_id": str(_CHANNEL),
            "reply_to_message_id": str(request_message_id),
            "response": response,
        }
    )


@pytest.mark.parametrize(
    ("request_message_id", "response", "selected_count", "first_selected"),
    [
        (
            _CHOOSE_ONE_REQUEST_ID,
            {"intent": "choose_one", "custom_text": "Oat milk"},
            0,
            None,
        ),
        (
            _CHOOSE_ONE_REQUEST_ID,
            {"intent": "choose_one", "selected_value": "tea", "custom_text": "hot"},
            1,
            "tea",
        ),
        (
            _CHOOSE_MANY_REQUEST_ID,
            {"intent": "choose_many", "custom_text": "sa"},
            0,
            None,
        ),
        (
            _CHOOSE_MANY_REQUEST_ID,
            {"intent": "choose_many", "selected_values": ["eu", "ap"]},
            2,
            "eu",
        ),
    ],
)
async def test_a_choice_is_answered_by_a_selection_by_text_or_by_both(
    tmp_path: Path,
    request_message_id: MessageId,
    response: dict[str, object],
    selected_count: int,
    first_selected: str | None,
) -> None:
    cards, context = await _opened(tmp_path)
    await _asks(context, _CHOOSE_ONE_REQUEST_ID, _CHOOSE_ONE)
    await _asks(context, _CHOOSE_MANY_REQUEST_ID, _CHOOSE_MANY)

    result = await _respond(
        cards, _choice_reply(request_message_id, response), "choice-1"
    )

    assert isinstance(result, Success)
    assert result.unwrap().count == selected_count
    assert result.unwrap().selected_value == first_selected
    assert await _response_count(context) == 1
    posted = await context.store.read(
        lambda rows: response_to(rows, request_message_id)
    )
    assert posted is not None and posted.reply_to == request_message_id
    content = posted.content
    assert isinstance(content, InteractionResponseContent)
    answer = interaction_answer(
        response_message_id=str(posted.message_id), response=content.response
    )
    assert answer["other_text"] == str(response.get("custom_text", ""))
    if request_message_id == _CHOOSE_ONE_REQUEST_ID:
        assert answer["value"] == first_selected
    else:
        assert answer["values"] == list(response.get("selected_values", []))


@pytest.mark.parametrize(
    "response",
    [
        {"intent": "choose_one"},
        {"intent": "choose_one", "custom_text": "   "},
        {"intent": "choose_many", "selected_values": [], "custom_text": ""},
    ],
)
def test_a_choice_reply_with_neither_a_selection_nor_text_is_not_a_reply(
    response: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        _choice_reply(_CHOOSE_ONE_REQUEST_ID, response)


async def test_the_public_route_admits_text_alone_and_refuses_an_empty_choice(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as raw:
            statuses = [
                (
                    await raw.post(
                        f"/api/v1/contexts/{_CONTEXT}/channels/messages/respond",
                        json={
                            "channel_id": str(_CHANNEL),
                            "reply_to_message_id": str(_CHOOSE_ONE_REQUEST_ID),
                            "response": response,
                        },
                        headers={"Idempotency-Key": f"choice-route-{index}"},
                    )
                ).status_code
                for index, response in enumerate(
                    (
                        {"intent": "choose_one"},
                        {"intent": "choose_one", "custom_text": "Oat milk"},
                        {"intent": "choose_one", "selected_value": "tea"},
                    )
                )
            ]

    empty, text_only, selected = statuses
    assert empty == 400
    # Neither reply is refused as malformed: both reach the Job lookup, which
    # answers the same way for a Job this instance does not hold.
    assert text_only == selected
    assert text_only == 404


def test_parsed_multi_field_and_secret_answers_map_by_declared_field_key() -> None:
    declared_input = tuple(field.key for field in _COLLECT_INPUT.fields)
    declared_secret = tuple(field.key for field in _COLLECT_SECRET.fields)
    parsed_input = _parsed_response(
        str(_INPUT_REQUEST_ID),
        {
            "intent": "collect_input",
            "answers": [
                {"field_key": "summary", "value": "first release"},
                {"field_key": "notes", "value": "no migrations"},
            ],
        },
    )
    parsed_secret = _parsed_response(
        str(_SECRET_REQUEST_ID),
        {
            "intent": "collect_secret",
            "scope": "context",
            "answers": [
                {
                    "field_key": "username",
                    "secret_name": "username",  # pragma: allowlist secret
                    "secret_revision": "1",
                },
                {
                    "field_key": "password",
                    "secret_name": "password",  # pragma: allowlist secret
                    "secret_revision": "1",
                },
            ],
        },
    )

    assert isinstance(parsed_input, CollectInputResponse)
    assert isinstance(parsed_secret, CollectSecretResponse)
    assert tuple(answer.field_key for answer in parsed_input.answers) == declared_input
    assert (
        tuple(answer.field_key for answer in parsed_secret.answers) == declared_secret
    )
    assert {answer.field_key: answer.value for answer in parsed_input.answers} == {
        "summary": "first release",
        "notes": "no migrations",
    }


async def test_unknown_or_missing_required_fields_are_unprocessable(
    tmp_path: Path,
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    unknown_cards, unknown_context = await _opened(tmp_path / "a")
    await _asks(unknown_context, _SECRET_REQUEST_ID, _COLLECT_SECRET)
    missing_cards, missing_context = await _opened(tmp_path / "b")
    await _asks(missing_context, _SECRET_REQUEST_ID, _COLLECT_SECRET)

    unknown = await _secret_use_cases(tmp_path / "unknown", unknown_cards).respond(
        _CONTEXT,
        SecretInteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_SECRET_REQUEST_ID),
            scope=OwnerScopeKind.CONTEXT,
            answers=(
                PlaintextSecretAnswer(field_key="username", value="alice"),
                PlaintextSecretAnswer(field_key="password", value="secret"),
                PlaintextSecretAnswer(field_key="totp", value="000000"),
            ),
        ),
        call_context=_mutation_context("secret-unknown"),
    )
    missing = await _secret_use_cases(tmp_path / "missing", missing_cards).respond(
        _CONTEXT,
        SecretInteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_SECRET_REQUEST_ID),
            scope=OwnerScopeKind.CONTEXT,
            answers=(PlaintextSecretAnswer(field_key="username", value="alice"),),
        ),
        call_context=_mutation_context("secret-missing"),
    )

    assert isinstance(unknown, Failure)
    assert isinstance(unknown.failure(), ValidationBoundaryError)
    assert unknown_cards.submitted == []
    assert isinstance(missing, Failure)
    assert isinstance(missing.failure(), ValidationBoundaryError)
    assert missing_cards.submitted == []


def test_reply_parsing_is_a_pure_boundary_transformation() -> None:
    event = _interaction_event(
        str(_APPROVAL_REQUEST_ID),
        {"intent": "approval", "decision": "approve"},
    )
    profile = _provider_profile()

    first = normalize_im_event(profile, event, occurred_at=OccurredAt(30.0))
    second = normalize_im_event(profile, event, occurred_at=OccurredAt(30.0))

    assert first == second
    assert first.interaction_parent == _APPROVAL_REQUEST_ID
    assert isinstance(first.content, InteractionResponseContent)


async def test_approval_and_confirmation_requests_preserve_canonical_data(
    tmp_path: Path,
) -> None:
    _cards, context = await _opened(tmp_path)
    await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL, run_id=_RELEASED_RUN)
    await _asks(context, _CONFIRMATION_REQUEST_ID, _CONFIRMATION, run_id=_RELEASED_RUN)
    authorization = await _view(context, _APPROVAL_REQUEST_ID)
    access = await _view(context, _CONFIRMATION_REQUEST_ID)

    assert isinstance(authorization.data, ChannelInteractionRequestData)
    assert isinstance(access.data, ChannelInteractionRequestData)
    assert (authorization.data.context_id, authorization.data.inference_id) == (
        _CONTEXT,
        _RELEASED_RUN,
    )
    assert (access.data.context_id, access.data.inference_id) == (
        _CONTEXT,
        _RELEASED_RUN,
    )
    assert authorization.data.request == _APPROVAL
    assert access.data.request == _CONFIRMATION


async def test_input_and_secret_requests_preserve_canonical_data(
    tmp_path: Path,
) -> None:
    _cards, context = await _opened(tmp_path)
    await _asks(context, _INPUT_REQUEST_ID, _COLLECT_INPUT)
    await _asks(context, _SECRET_REQUEST_ID, _COLLECT_SECRET)
    input_view = await _view(context, _INPUT_REQUEST_ID)
    secret_view = await _view(context, _SECRET_REQUEST_ID)

    assert isinstance(input_view.data, ChannelInteractionRequestData)
    assert isinstance(secret_view.data, ChannelInteractionRequestData)
    assert input_view.data.request == _COLLECT_INPUT
    assert input_view.data.request.fields[0].default == "first release"
    assert secret_view.data.request == _COLLECT_SECRET


async def test_ordinary_and_malformed_content_fabricate_no_interaction_data(
    tmp_path: Path,
) -> None:
    _cards, context = await _opened(tmp_path)
    await _says(context, await context.runs("speaking"))
    text_view = await _view(context, _TEXT_MESSAGE_ID)

    assert text_view.data == ChannelTextMessageData(text="hello")
    with pytest.raises(ValidationError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=_RELEASED_RUN,
            request={"intent": "approval"},
        )
    with pytest.raises(ValidationError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=_RELEASED_RUN,
            request={"title": "Approve", "body": ""},
        )


async def test_canonical_step_identity_survives_independently_of_interaction_metadata(
    tmp_path: Path,
) -> None:
    _cards, context = await _opened(tmp_path)
    claim = await context.runs("speaking")
    await _says(context, claim)
    text_view = await _view(context, _TEXT_MESSAGE_ID)

    assert text_view.meta.origin is not None
    assert text_view.meta.origin.code_run_id == claim.code_run_id
    assert isinstance(text_view.data, ChannelTextMessageData)


async def test_projection_contains_no_runtime_object_or_continuation_callback(
    tmp_path: Path,
) -> None:
    _cards, context = await _opened(tmp_path)
    await _says(context, await context.runs("speaking"))
    await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL)
    await _asks(context, _SECRET_REQUEST_ID, _COLLECT_SECRET)

    for message_id in (_TEXT_MESSAGE_ID, _APPROVAL_REQUEST_ID, _SECRET_REQUEST_ID):
        view = await _view(context, message_id)
        rendered = view.model_dump(mode="json")
        assert _is_plain_json(rendered)
        assert not any(callable(value) for value in rendered["meta"].values())


def _is_plain_json(value: object) -> bool:
    if value is None or isinstance(value, str | int | float | bool):
        return True
    if isinstance(value, list):
        return all(_is_plain_json(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _is_plain_json(item) for key, item in value.items()
        )
    return False


# --- RESIDUAL-INTERACTION-RESPONSE-001 -------------------------------------


async def test_owning_run_never_comes_from_a_caller_supplied_hint(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _asks(context, _INPUT_REQUEST_ID, _COLLECT_INPUT, run_id=_RELEASED_RUN)

    result = await _respond(
        cards,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_INPUT_REQUEST_ID),
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="summary", value="continue"),),
            ),
        ),
        "derived-1",
    )

    assert isinstance(result, Success), result
    assert (result.unwrap().context_id, result.unwrap().run_id) == (
        _CONTEXT,
        _RELEASED_RUN,
    )


async def test_non_interaction_target_and_intent_mismatch_are_unprocessable(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _says(context, await context.runs("speaking"))
    await _asks(context, _APPROVAL_REQUEST_ID, _APPROVAL)

    on_text = await _respond(
        cards,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_TEXT_MESSAGE_ID),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.APPROVE,
            ),
        ),
        "unprocessable-1",
    )
    mismatched = await _respond(
        cards,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_APPROVAL_REQUEST_ID),
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="summary", value="wrong intent"),),
            ),
        ),
        "unprocessable-2",
    )

    assert isinstance(on_text, Failure)
    assert isinstance(on_text.failure(), ValidationBoundaryError)
    assert isinstance(mismatched, Failure)
    assert isinstance(mismatched.failure(), ValidationBoundaryError)
    assert cards.submitted == []


async def test_valid_response_returns_canonical_identity_and_one_continuation(
    tmp_path: Path,
) -> None:
    cards, context = await _opened(tmp_path)
    await _code_asks(context)
    command_id = derive_ingress_command_id(
        IdempotencyKey("canonical-1"),
        RESOLVE_INTERACTION,
    )

    result = await _respond(
        cards, _approval_reply(ApprovalDecision.APPROVE), "canonical-1"
    )

    assert isinstance(result, Success)
    assert result.unwrap().message_id == derive_message_id(command_id, 0)
    assert [command.command_id for command in _answers(cards)] == [command_id]


async def test_remote_sdk_and_raw_http_share_the_interaction_failure_contract(
    tmp_path: Path,
) -> None:
    reply = InteractionReply(
        channel_id=str(_CHANNEL),
        reply_to_message_id=str(_APPROVAL_REQUEST_ID),
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=ApprovalDecision.APPROVE,
        ),
    )
    app = create_test_http_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as raw:
            raw_response = await raw.post(
                f"/api/v1/contexts/{_CONTEXT}/channels/messages/respond",
                json=reply.model_dump(mode="json"),
                headers={"Idempotency-Key": "parity-1"},
            )
    async with open_test_http_client(tmp_path) as client:
        sdk_result = await client.interactions.respond(
            SdkContextId(str(_CONTEXT)),
            SdkInteractionReply.model_validate(reply.model_dump(mode="json")),
            idempotency_key=IdempotencyKey("parity-1"),
        )

    problem = raw_response.json()["detail"]
    failure = sdk_result.failure()

    assert raw_response.status_code >= 400
    assert isinstance(sdk_result, Failure)
    assert isinstance(failure, RemoteProblem)
    assert failure.code.value == problem["code"]
    assert failure.message == problem["message"]


pytestmark = pytest.mark.contract_family("runtime.execution")
