"""Behavior of canonical interaction projection, parsing, response, resolution.

The application boundary (``InteractionUseCases`` / ``SecretInteractionUseCases``),
the public Channel Message projection, the provider ingress normalizer, the real
public HTTP application and the generated Remote SDK are the only surfaces used.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import operator_channel_state
from helpers.context_definitions import context_commands
from helpers.http_app import create_test_http_app, http_app_token, open_test_http_client
from helpers.instance_state import build_empty_instance_settings
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import (
    ChannelInteractionRequestData,
    ChannelMessageView,
    ChannelTextMessageData,
    CommunicationOrigin,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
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
    InteractionResponse,
    SecretField,
    interaction_answer,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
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
    NotFoundBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.channel_use_cases import channel_message_view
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
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    denied_permission_request,
    interaction_response_for,
    message_by_id,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    CommunicationState,
    EndpointProjection,
    reduce_communication,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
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
    RuntimeComponentId,
    StepId,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import InteractionReply as SdkInteractionReply
from perdura.sdk.errors import RemoteProblem
from pydantic import BaseModel, ValidationError
from returns.result import Failure, Success

_CONTEXT = LONG_CONTEXT_ID
_RUN = RunId("run-0")
_CHANNEL = operator_channel_id(_CONTEXT)
_RUN_STEP = StepId(f"{_RUN}:step-0")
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


def _fact(
    message_id: str, name: MessageName, payload: BaseModel, *, at: float
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("residual-interaction"),
            ),
            at=OccurredAt(at),
        ),
        data=payload,
    )


def _communication_state(
    *,
    with_approval: bool = False,
    with_confirmation: bool = False,
    with_input: bool = False,
    with_secret: bool = False,
    with_choices: bool = False,
    with_response_to_approval: bool = False,
    request_run_id: RunId = _RUN,
) -> CommunicationState:
    context_endpoint = context_endpoint_id(_CONTEXT)
    state = operator_channel_state(str(_CONTEXT))
    facts = [
        _fact(
            str(_TEXT_MESSAGE_ID),
            MESSAGE_POSTED,
            MessagePosted(
                channel_id=_CHANNEL,
                sender_endpoint_id=context_endpoint,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="hello",
                ),
                attachments=(),
                origin=CommunicationOrigin(
                    context_id=_CONTEXT, run_id=_RUN, step_id=_RUN_STEP
                ),
            ),
            at=6.0,
        )
    ]
    requests: list[tuple[str, object, float]] = []
    if with_approval:
        requests.append((str(_APPROVAL_REQUEST_ID), _APPROVAL, 7.0))
    if with_confirmation:
        requests.append((str(_CONFIRMATION_REQUEST_ID), _CONFIRMATION, 7.5))
    if with_input:
        requests.append((str(_INPUT_REQUEST_ID), _COLLECT_INPUT, 8.0))
    if with_secret:
        requests.append((str(_SECRET_REQUEST_ID), _COLLECT_SECRET, 9.0))
    if with_choices:
        requests.append((str(_CHOOSE_ONE_REQUEST_ID), _CHOOSE_ONE, 9.5))
        requests.append((str(_CHOOSE_MANY_REQUEST_ID), _CHOOSE_MANY, 9.6))
    for message_id, request, at in requests:
        facts.append(
            _fact(
                message_id,
                MESSAGE_POSTED,
                MessagePosted(
                    channel_id=_CHANNEL,
                    sender_endpoint_id=context_endpoint,
                    content=InteractionRequestContent(
                        kind=MessageContentKind.INTERACTION_REQUEST,
                        context_id=_CONTEXT,
                        run_id=request_run_id,
                        request=request,
                    ),
                    attachments=(),
                    origin=CommunicationOrigin(
                        context_id=_CONTEXT, run_id=_RUN, step_id=_RUN_STEP
                    ),
                ),
                at=at,
            )
        )
    for fact in facts:
        state = reduce_communication(state, fact)
    if with_response_to_approval:
        state = reduce_communication(
            state,
            _committed_response_fact(),
        )
    return state


def _committed_response_fact() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("existing-approval-response"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=dashboard_endpoint_id(_CONTEXT),
            ),
            at=OccurredAt(10.0),
            reply_to=_APPROVAL_REQUEST_ID,
        ),
        data=MessagePosted(
            channel_id=_CHANNEL,
            sender_endpoint_id=dashboard_endpoint_id(_CONTEXT),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
            attachments=(),
            origin=None,
        ),
    )


class _ContextAccess:
    """Native Context/Run snapshot and canonical Context command composition."""

    def __init__(
        self,
        communication: CommunicationState,
        *,
        run_phase: RunPhase = RunPhase.RUNNING,
    ) -> None:
        state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
        record = state.record.model_copy(
            update={"opened_message_id": MessageId("context-opened")}
        )
        state = state.model_copy(update={"record": record})
        run = run_by_id(state, _RUN).model_copy(
            update={
                "phase": run_phase,
                "configuration": resolve_context(ContextLineage(nodes=(record,))),
            }
        )
        native_state = state.with_execution(run).model_copy(
            update={"communication": communication}
        )
        assert isinstance(native_state, ContextState)
        self.state: ContextState = native_state
        self.commands: list[Command] = []
        self._receipts: dict[str, AppendReceipt] = {}
        self._next_log_position = len(communication.all_messages()) + 1

    @asynccontextmanager
    async def hold(self):
        yield

    async def snapshot(self, call_context, context_id: ContextId) -> ContextState:
        del call_context
        if context_id != _CONTEXT:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        return self.state

    async def require_context_access_held(self, context_id: ContextId) -> None:
        if context_id != _CONTEXT:
            raise AssertionError(f"unexpected context_id={context_id!r}")

    def command_time(self) -> OccurredAt:
        return OccurredAt(20.0)

    async def submit(
        self, call_context, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        del call_context
        if context_id != _CONTEXT:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        replay = self._receipts.get(str(command.command_id))
        if replay is not None:
            return replay
        definitions = context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=30)
        )
        definition = next(item for item in definitions if item.name == command.name)
        if not definition.authorizer(command.data, self.state):
            raise ContextCommandRefused(
                f"Context command is not authorized: {command.name}"
            )
        facts = definition.decision(command.data, self.state)
        reducers = {item.name: item.reducer for item in context_message_definitions()}
        for fact in facts:
            reduced_state = reducers[fact.meta.name](self.state, fact)
            assert isinstance(reduced_state, ContextState)
            self.state = reduced_state
        self.commands.append(command)
        first_position = self._next_log_position
        last_position = first_position + len(facts) - 1
        self._next_log_position = last_position + 1
        receipt = AppendReceipt(
            first_position=LogPosition(first_position),
            last_position=LogPosition(last_position),
            message_ids=tuple(fact.meta.id for fact in facts),
        )
        self._receipts[str(command.command_id)] = receipt
        return receipt


class _IngressSessions:
    def __init__(self) -> None:
        self.registered: list[GatewaySession] = []

    async def register(
        self, session: GatewaySession, *, operation_id: OperationId
    ) -> None:
        self.registered.append(session)


class _IngressRuntime:
    def __init__(self, access: _ContextAccess) -> None:
        self.access = access
        self.state = InstanceState(settings=build_empty_instance_settings())

    def context_ids(self) -> tuple[ContextId, ...]:
        return (_CONTEXT,)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.access.snapshot(None, context_id)

    def command_time(self) -> OccurredAt:
        return self.access.command_time()

    def new_deadline(self):
        return actor_test_deadline()

    async def submit(self, context_id, command, *, deadline):
        return await self.access.submit(None, context_id, command)

    async def submit_instance(self, command):
        raise AssertionError("Session discovery uses its explicit recording port")

    async def read_instance_command_receipt(self, command_id):
        # This interaction fixture has no independently preserved Source.
        return None

    def context_resource_service(self, context_id):
        raise AssertionError("Approval responses carry no attachments")


def _provider_approval(
    decision: ApprovalDecision, *, endpoint_owner: ContextId = _CONTEXT
):
    access = _ContextAccess(_communication_state(with_approval=True))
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
    communication = access.state.communication
    access.state = access.state.model_copy(
        update={
            "communication": communication.model_copy(
                update={
                    "endpoints": (
                        *communication.endpoints,
                        EndpointProjection(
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
                            registered_at=OccurredAt(2),
                        ),
                    ),
                    "memberships": (
                        *communication.memberships,
                        ChannelMembership(channel_id=_CHANNEL, endpoint_id=endpoint_id),
                    ),
                }
            )
        }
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
    service = CommunicationIngressService(
        _IngressRuntime(access),
        sessions=_IngressSessions(),
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )
    return access, service, profile, event


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
async def test_provider_approval_uses_the_canonical_local_rule_writer(decision):
    access, service, profile, event = _provider_approval(decision)
    result = await service.ingest_provider_event(profile, event)
    assert result is not None and result.route_count == 1
    response = interaction_response_for(
        access.state.communication, _APPROVAL_REQUEST_ID
    )
    assert response is not None
    requirements = _APPROVAL.permissions[0].requirements
    assert resolve_context_permissions(
        ContextLineage(nodes=(access.state.record,)),
        requirements,
        goal_epoch=access.state.record.permission_goal_epoch,
    ).permits_effect
    assert all(
        rule.owner_context_id == _CONTEXT
        for rule in access.state.record.declarations.permissions.rules
    )
    once = access.state
    replayed = await service.ingest_provider_event(profile, event)
    assert replayed is not None and replayed.route_count == 1
    assert access.state == once


async def test_provider_decline_preserves_the_answer_without_a_permission_grant():
    access, service, profile, event = _provider_approval(ApprovalDecision.DENY)
    before = access.state.record.declarations.permissions
    await service.ingest_provider_event(profile, event)
    assert (
        interaction_response_for(access.state.communication, _APPROVAL_REQUEST_ID)
        is not None
    )
    assert access.state.record.declarations.permissions == before
    request = message_by_id(access.state.communication, _APPROVAL_REQUEST_ID)
    assert request is not None and isinstance(
        request.content, InteractionRequestContent
    )
    assert isinstance(request.content.request, ApprovalRequest)
    requirement = request.content.request.permissions[0].requirements[0]
    assert (
        denied_permission_request(
            access.state.communication,
            context_id=access.state.record.context_id,
            goal_epoch=access.state.record.permission_goal_epoch,
            stands=partial(refusal_stands, access.state),
            requirement=requirement,
        )
        is not None
    )


@pytest.mark.parametrize(
    "decision", (ApprovalDecision.APPROVE, ApprovalDecision.ALWAYS)
)
@pytest.mark.parametrize("refusal", ("wrong_owner", "later_goal"))
async def test_provider_approval_cannot_authorize_another_owner_or_goal(
    decision, refusal
):
    owner = ContextId("another-owner") if refusal == "wrong_owner" else _CONTEXT
    access, service, profile, event = _provider_approval(decision, endpoint_owner=owner)
    if refusal == "later_goal":
        access.state = access.state.model_copy(
            update={
                "record": access.state.record.model_copy(
                    update={"permission_goal_epoch": 1}
                )
            }
        )
    before = access.state
    with pytest.raises(InboundEventRefused):
        await service.ingest_provider_event(profile, event)
    assert access.state == before


async def test_an_agent_event_cannot_answer_the_operator_approval():
    access, service, profile, event = _provider_approval(ApprovalDecision.APPROVE)
    before = access.state
    assert (
        await service.ingest_provider_event(
            profile, event.model_copy(update={"role": IMRole.AGENT})
        )
        is None
    )
    assert access.state == before


async def test_ordinary_approval_shaped_text_cannot_grant_permissions():
    access, service, profile, event = _provider_approval(ApprovalDecision.APPROVE)
    await service.ingest_provider_event(
        profile, event.model_copy(update={"text": "approve", "raw": {}})
    )
    assert (
        interaction_response_for(access.state.communication, _APPROVAL_REQUEST_ID)
        is None
    )
    assert access.state.record.declarations.permissions.rules == ()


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
    tmp_path: Path, runtime: _ContextAccess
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


def _answers(access: _ContextAccess) -> list[Command]:
    """The answers submitted; each is followed by its reader's read-cursor advance."""
    return [
        command for command in access.commands if command.name == RESOLVE_INTERACTION
    ]


def _posted(access: _ContextAccess, index: int):
    command = _answers(access)[index]
    assert command.name == RESOLVE_INTERACTION
    resolved = ResolveInteraction.model_validate(command.data)
    return access.state.communication.posted_message(resolved.response_message_id)


def _resolved_interaction(access: _ContextAccess, index: int) -> ResolveInteraction:
    return ResolveInteraction.model_validate(_answers(access)[index].data)


def _view(state: CommunicationState, message_id: MessageId) -> ChannelMessageView:
    posted = state.posted_message(message_id)
    context_state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    context_state = context_state.model_copy(update={"communication": state})
    return channel_message_view(posted, state=context_state)


# --- RESIDUAL-INTERACTION-RESOLUTION-001 -----------------------------------


async def test_response_identity_is_derived_from_canonical_state_only() -> None:
    access = _ContextAccess(
        _communication_state(with_approval=True),
    )

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("approval-1"),
    )
    committed = _resolved_interaction(access, 0)

    assert isinstance(result, Success), result.failure().problem.message
    assert (result.unwrap().context_id, result.unwrap().run_id) == (_CONTEXT, _RUN)
    assert committed.context_id == _CONTEXT
    assert committed.run_id == _RUN
    assert committed.channel_id == _CHANNEL
    assert committed.request_message_id == _APPROVAL_REQUEST_ID
    assert committed.sender_endpoint_id == dashboard_endpoint_id(_CONTEXT)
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


async def test_approval_and_form_values_commit_one_typed_response_each() -> None:
    approval_access = _ContextAccess(_communication_state(with_approval=True))
    form_access = _ContextAccess(_communication_state(with_input=True))

    approval_result = await InteractionUseCases(
        approval_access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(approval_access),
    ).respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.ALWAYS, "ship it"),
        call_context=_mutation_context("approval-2"),
    )
    form_result = await InteractionUseCases(
        form_access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(form_access),
    ).respond(
        _CONTEXT,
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
        call_context=_mutation_context("form-1"),
    )

    assert isinstance(approval_result, Success)
    assert isinstance(form_result, Success)
    assert len(_answers(approval_access)) == 1
    assert len(_answers(form_access)) == 1
    assert _answers(approval_access)[0].name == RESOLVE_INTERACTION
    approval_command = _resolved_interaction(approval_access, 0)
    form_content = _posted(form_access, 0).content
    assert approval_command.response == ApprovalResponse(
        intent=InteractionIntent.APPROVAL,
        decision=ApprovalDecision.ALWAYS,
        comment="ship it",
    )
    assert isinstance(form_content, InteractionResponseContent)
    assert isinstance(form_content.response, CollectInputResponse)
    assert approval_result.unwrap().decision == ApprovalDecision.ALWAYS.value
    assert form_result.unwrap().count == 2


async def test_secret_answers_never_expose_plaintext_in_channel_projections(
    tmp_path: Path,
) -> None:
    access = _ContextAccess(_communication_state(with_secret=True))

    result = await _secret_use_cases(tmp_path, access).respond(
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
    resolved = ResolveInteraction.model_validate(_answers(access)[0].data)
    content = _posted(access, 0).content

    assert isinstance(result, Success)
    assert isinstance(content, InteractionResponseContent)
    response = content.response
    assert isinstance(response, CollectSecretResponse)
    assert tuple(answer.field_key for answer in response.answers) == (
        "username",
        "password",
    )
    assert resolved.secret_bindings
    assert response.scope is OwnerScopeKind.CONTEXT
    projection = _view(
        access.state.communication,
        resolved.response_message_id,
    )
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


@pytest.mark.parametrize(
    ("state_kwargs", "run_phase", "request_run_id"),
    [
        (
            {"with_approval": True, "with_response_to_approval": True},
            RunPhase.RUNNING,
            _RUN,
        ),
        ({"with_approval": True}, RunPhase.RUNNING, RunId("missing-run")),
    ],
    ids=("already-resolved", "missing-owner"),
)
async def test_unresolvable_interaction_requests_conflict_without_continuation(
    state_kwargs: dict[str, bool],
    run_phase: RunPhase,
    request_run_id: RunId,
) -> None:
    access = _ContextAccess(
        _communication_state(**state_kwargs, request_run_id=request_run_id),
        run_phase=run_phase,
    )

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("conflict-1"),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ConflictBoundaryError)
    assert access.commands == []


@pytest.mark.parametrize(
    "run_phase", [RunPhase.SUCCEEDED, RunPhase.CANCELLED, RunPhase.QUEUED]
)
async def test_recorded_request_remains_answerable_without_changing_its_run_phase(
    run_phase: RunPhase,
) -> None:
    access = _ContextAccess(
        _communication_state(with_approval=True), run_phase=run_phase
    )
    use_cases = InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    )
    # A denial records the person's answer; it grants nothing to a finished task.
    reply = _approval_reply(ApprovalDecision.DENY)
    call = _mutation_context("late-recorded-request")

    first = await use_cases.respond(_CONTEXT, reply, call_context=call)
    retry = await use_cases.respond(_CONTEXT, reply, call_context=call)

    assert isinstance(first, Success), first
    assert retry == first
    assert len(_answers(access)) == 1
    assert _answers(access)[0].name == RESOLVE_INTERACTION
    assert run_by_id(access.state, _RUN).phase is run_phase


@pytest.mark.parametrize(
    "run_phase", [RunPhase.SUCCEEDED, RunPhase.CANCELLED, RunPhase.QUEUED]
)
async def test_an_approval_of_a_task_that_is_no_longer_current_conflicts(
    run_phase: RunPhase,
) -> None:
    access = _ContextAccess(
        _communication_state(with_approval=True), run_phase=run_phase
    )

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("approve-stale-task"),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ConflictBoundaryError)
    assert access.commands == []
    assert run_by_id(access.state, _RUN).phase is run_phase


async def test_repeated_submission_keeps_one_committed_response_identity() -> None:
    access = _ContextAccess(_communication_state(with_approval=True))
    use_cases = InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    )

    first = await use_cases.respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("idempotent-1"),
    )
    second = await use_cases.respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("idempotent-1"),
    )
    expected_message_id = derive_message_id(
        derive_ingress_command_id(IdempotencyKey("idempotent-1"), RESOLVE_INTERACTION),
        0,
    )

    assert isinstance(first, Success)
    assert first.unwrap().message_id == expected_message_id
    assert isinstance(second, Success)
    assert second.unwrap().message_id == expected_message_id
    assert len(_answers(access)) == 1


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
    request_message_id: MessageId,
    response: dict[str, object],
    selected_count: int,
    first_selected: str | None,
) -> None:
    access = _ContextAccess(_communication_state(with_choices=True))

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        _choice_reply(request_message_id, response),
        call_context=_mutation_context("choice-1"),
    )

    assert isinstance(result, Success)
    assert result.unwrap().count == selected_count
    assert result.unwrap().selected_value == first_selected
    assert len(_answers(access)) == 1
    posted = _posted(access, 0)
    assert posted.reply_to == request_message_id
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
    unknown_access = _ContextAccess(_communication_state(with_secret=True))
    missing_access = _ContextAccess(_communication_state(with_secret=True))

    unknown = await _secret_use_cases(tmp_path / "unknown", unknown_access).respond(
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
    missing = await _secret_use_cases(tmp_path / "missing", missing_access).respond(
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
    assert unknown_access.commands == []
    assert isinstance(missing, Failure)
    assert isinstance(missing.failure(), ValidationBoundaryError)
    assert missing_access.commands == []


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


def test_approval_and_confirmation_requests_preserve_canonical_data() -> None:
    state = _communication_state(with_approval=True, with_confirmation=True)
    authorization = _view(state, _APPROVAL_REQUEST_ID)
    access = _view(state, _CONFIRMATION_REQUEST_ID)

    assert isinstance(authorization.data, ChannelInteractionRequestData)
    assert isinstance(access.data, ChannelInteractionRequestData)
    assert (authorization.data.context_id, authorization.data.inference_id) == (
        _CONTEXT,
        _RUN,
    )
    assert (access.data.context_id, access.data.inference_id) == (_CONTEXT, _RUN)
    assert authorization.data.request == _APPROVAL
    assert access.data.request == _CONFIRMATION


def test_input_and_secret_requests_preserve_canonical_data() -> None:
    input_view = _view(_communication_state(with_input=True), _INPUT_REQUEST_ID)
    secret_view = _view(_communication_state(with_secret=True), _SECRET_REQUEST_ID)

    assert isinstance(input_view.data, ChannelInteractionRequestData)
    assert isinstance(secret_view.data, ChannelInteractionRequestData)
    assert input_view.data.request == _COLLECT_INPUT
    assert input_view.data.request.fields[0].default == "first release"
    assert secret_view.data.request == _COLLECT_SECRET


def test_ordinary_and_malformed_content_fabricate_no_interaction_data() -> None:
    text_view = _view(_communication_state(), _TEXT_MESSAGE_ID)

    assert text_view.data == ChannelTextMessageData(text="hello")
    with pytest.raises(ValidationError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=_RUN,
            request={"intent": "approval"},
        )
    with pytest.raises(ValidationError):
        InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=_RUN,
            request={"title": "Approve", "body": ""},
        )


def test_canonical_step_identity_survives_independently_of_interaction_metadata() -> (
    None
):
    text_view = _view(_communication_state(), _TEXT_MESSAGE_ID)

    assert text_view.meta.origin is not None
    assert text_view.meta.origin.code_run_id == _RUN_STEP
    assert isinstance(text_view.data, ChannelTextMessageData)


def test_projection_contains_no_runtime_object_or_continuation_callback() -> None:
    views = (
        _view(_communication_state(), _TEXT_MESSAGE_ID),
        _view(_communication_state(with_approval=True), _APPROVAL_REQUEST_ID),
        _view(_communication_state(with_secret=True), _SECRET_REQUEST_ID),
    )

    for view in views:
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


async def test_owning_run_never_comes_from_a_caller_supplied_hint() -> None:
    access = _ContextAccess(
        _communication_state(with_input=True), run_phase=RunPhase.WAITING
    )

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_INPUT_REQUEST_ID),
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="summary", value="continue"),),
            ),
        ),
        call_context=_mutation_context("derived-1"),
    )

    assert isinstance(result, Success)
    assert (result.unwrap().context_id, result.unwrap().run_id) == (_CONTEXT, _RUN)


async def test_missing_interaction_request_is_typed_not_found() -> None:
    access = _ContextAccess(_communication_state(with_approval=True))

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id="absent-request",
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.APPROVE,
            ),
        ),
        call_context=_mutation_context("not-found-1"),
    )

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), NotFoundBoundaryError)
    assert access.commands == []


async def test_non_interaction_target_and_intent_mismatch_are_unprocessable() -> None:
    text_access = _ContextAccess(_communication_state(with_approval=True))
    mismatch_access = _ContextAccess(_communication_state(with_approval=True))

    on_text = await InteractionUseCases(
        text_access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(text_access),
    ).respond(
        _CONTEXT,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_TEXT_MESSAGE_ID),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.APPROVE,
            ),
        ),
        call_context=_mutation_context("unprocessable-1"),
    )
    mismatched = await InteractionUseCases(
        mismatch_access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(mismatch_access),
    ).respond(
        _CONTEXT,
        InteractionReply(
            channel_id=str(_CHANNEL),
            reply_to_message_id=str(_APPROVAL_REQUEST_ID),
            response=CollectInputResponse(
                intent=InteractionIntent.COLLECT_INPUT,
                answers=(InputAnswer(field_key="summary", value="wrong intent"),),
            ),
        ),
        call_context=_mutation_context("unprocessable-2"),
    )

    assert isinstance(on_text, Failure)
    assert isinstance(on_text.failure(), ValidationBoundaryError)
    assert text_access.commands == []
    assert isinstance(mismatched, Failure)
    assert isinstance(mismatched.failure(), ValidationBoundaryError)
    assert mismatch_access.commands == []


async def test_valid_response_returns_canonical_identity_and_one_continuation() -> None:
    access = _ContextAccess(_communication_state(with_approval=True))
    command_id = derive_ingress_command_id(
        IdempotencyKey("canonical-1"),
        RESOLVE_INTERACTION,
    )

    result = await InteractionUseCases(
        access,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(access),
    ).respond(
        _CONTEXT,
        _approval_reply(ApprovalDecision.APPROVE),
        call_context=_mutation_context("canonical-1"),
    )

    assert isinstance(result, Success)
    assert result.unwrap().message_id == derive_message_id(command_id, 0)
    assert [command.command_id for command in _answers(access)] == [command_id]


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
