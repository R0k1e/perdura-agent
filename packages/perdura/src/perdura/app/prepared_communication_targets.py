"""Prepare canonical Channel authority and immutable external delivery targets."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlencode

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, context_endpoint_id
from perdura.abi.plugin.gateway import IMOperationPort, gateway_profile_id
from perdura.abi.plugin.im_profile import IMPluginConfig, resolve_im_profile_owner
from perdura.abi.plugin.messaging_identity import (
    owns_setup_counterpart,
    resolve_bound_im_account,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.message_commands import DirectDeliveryTarget
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    MessagingDeliveryBinding,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import channel_by_id, message_by_id
from perdura.kernel.context.code_run_definitions import continued_inference
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunSettlement,
    CodeRunStillRunning,
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DELIVERY_SUCCEEDED
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InstanceId,
    MessageId,
    OperationId,
    PluginName,
    RunId,
    SecretRevision,
)

if TYPE_CHECKING:
    pass


class ChannelTargetAuthority(Protocol):
    """Who sends: what names its accounts and the conversations it set up."""

    @property
    def instance_id(self) -> InstanceId: ...

    def bound_account(
        self, *, owner: IMProfileOwner, platform: str, name: str
    ) -> MessagingAccountPermissionObject: ...

    async def owns_counterpart(
        self, account: MessagingAccountPermissionObject, counterpart_id: str
    ) -> bool: ...


@dataclass(frozen=True)
class StepChannelTargetAuthority:
    """The sender is the Step whose kernel context this is."""

    ctx: StepKernelCtx

    @property
    def instance_id(self) -> InstanceId:
        return self.ctx.instance_id

    def bound_account(
        self, *, owner: IMProfileOwner, platform: str, name: str
    ) -> MessagingAccountPermissionObject:
        return resolve_bound_im_account(
            self.ctx, owner=owner, platform=platform, name=name
        )

    async def owns_counterpart(
        self, account: MessagingAccountPermissionObject, counterpart_id: str
    ) -> bool:
        return await owns_setup_counterpart(self.ctx, account, counterpart_id)


def context_secret_revisions(state: ContextState) -> dict[str, SecretRevision]:
    """The Context's current secret bindings by name."""

    return {
        str(item.name): item.revision
        for item in state.record.declarations.secret_bindings
    }


def setup_person_for_conversation(
    state: ContextState, account: MessagingAccountPermissionObject, chat_id: str
) -> str | None:
    """The person whose sign-in opened this conversation of the Context, if any."""

    for row in state.communication.endpoints:
        descriptor = row.endpoint.descriptor
        if (
            isinstance(descriptor, ImEndpointDescriptor)
            and descriptor.session == chat_id
            and descriptor.setup_account == account
            and descriptor.setup_person
            and descriptor.owner_context_id == state.record.context_id
            and descriptor.profile_id
            == gateway_profile_id(account.owner, account.platform, account.profile_name)
        ):
            return descriptor.setup_person
    return None


def channel_endpoints(
    state: ContextState, channel_id: ChannelId
) -> tuple[CommunicationEndpoint, ...]:
    return tuple(
        state.communication.endpoint(item.endpoint_id).endpoint
        for item in state.communication.memberships
        if item.channel_id == channel_id
    )


def channel_owner_context(state: ContextState, channel_id: ChannelId) -> ContextId:
    """The Context that owns a Channel this Context belongs to."""

    owners = {
        item.source_context_id
        # An owner that posted only inputs that ended still owns it.
        for item in state.inbox.all_entries()
        if item.channel_id == channel_id
        and item.source_context_id != state.record.context_id
    }
    if len(owners) > 1:
        raise ValueError("A Channel requires one canonical owning Context")
    return next(iter(owners)) if owners else state.record.context_id


async def channel_target_requirements(
    authority: ChannelTargetAuthority,
    *,
    channel_owner: ContextId,
    channel_id: ChannelId,
    sender_endpoint_id: EndpointId,
    endpoints: tuple[CommunicationEndpoint, ...],
    level: PermissionLevel,
) -> tuple[
    tuple[PermissionRequirement, ...],
    tuple[PermissionRequirement, ...],
    tuple[DirectDeliveryTarget, ...],
    tuple[EndpointId, ...],
]:
    channel = PermissionRequirement(
        object=ChannelPermissionObject(
            instance_id=authority.instance_id,
            context_id=channel_owner,
            channel_id=channel_id,
        ),
        level=level,
    )
    requirements = [channel]
    ownership = [channel]
    targets = []
    members = tuple(sorted(endpoint.endpoint_id for endpoint in endpoints))
    by_id = {endpoint.endpoint_id: endpoint for endpoint in endpoints}
    for endpoint_id in members:
        if endpoint_id == sender_endpoint_id:
            continue
        descriptor = by_id[endpoint_id].descriptor
        if not isinstance(descriptor, ImEndpointDescriptor):
            continue
        binding: MessagingDeliveryBinding
        if descriptor.platform == DASHBOARD_PLATFORM:
            binding = HostControlDeliveryBinding()
        else:
            if not descriptor.session:
                raise ValueError(
                    "External messaging requires an exact conversation target"
                )
            if descriptor.profile_owner is None:
                raise PermissionError(
                    "External counterpart has no canonical account owner"
                )
            account = authority.bound_account(
                owner=descriptor.profile_owner,
                platform=descriptor.platform,
                name=descriptor.connection,
            )
            if (
                descriptor.profile_owner != account.owner
                or descriptor.profile_id
                != gateway_profile_id(
                    account.owner, account.platform, account.profile_name
                )
            ):
                raise PermissionError(
                    "Channel account provenance differs from its canonical profile"
                )
            counterpart = PermissionRequirement(
                object=MessagingCounterpartPermissionObject(
                    instance_id=authority.instance_id,
                    account=account,
                    counterpart_kind=MessagingCounterpartKind.CHAT,
                    counterpart_id=descriptor.session,
                ),
                level=level,
            )
            requirements.append(counterpart)
            if await authority.owns_counterpart(account, descriptor.session):
                ownership.append(counterpart)
            binding = PreparedAccountDeliveryBinding(account=account)
        targets.append(
            DirectDeliveryTarget(
                endpoint_id=endpoint_id,
                provider_target=ImDeliveryTarget(
                    kind=DeliveryTargetKind.IM,
                    provider=descriptor.platform,
                    chat_id=descriptor.session or descriptor.connection,
                    profile_id=descriptor.profile_id,
                    profile_owner=descriptor.profile_owner,
                    binding=binding,
                ),
            )
        )
    return (
        tuple(dict.fromkeys(requirements)),
        tuple(dict.fromkeys(ownership)),
        tuple(targets),
        members,
    )


@dataclass(frozen=True)
class PreparedRequesterApprovalRoute:
    channel_id: ChannelId
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]


@dataclass(frozen=True)
class RequesterNotice:
    """What one chat is told of an approval that waits on the Dashboard."""

    channel_id: ChannelId
    target: DirectDeliveryTarget
    text: str


# The execution whose requester is asked: a Run, or the Inference that
# submitted the code that asks.
ApprovalAsker = RunId | ContextInferenceOrigin


class RequesterApprovalTargets(Protocol):
    async def prepare(
        self, state: ContextState, asker: ApprovalAsker, reader: CommunicationEndpoint
    ) -> PreparedRequesterApprovalRoute | None: ...

    async def notices(
        self, state: ContextState, asker: ApprovalAsker, request_message_id: MessageId
    ) -> tuple[RequesterNotice, ...]: ...


def _inputs_read_by(
    state: ContextState, admission: InferenceAdmission
) -> tuple[InboxEntry, ...] | None:
    """The inputs an Inference and those it continues claimed, when proven."""

    origin = admission.communication_origin
    predecessors = {str(admission.origin.operation_id)}
    previous = admission.continued_from
    while previous is not None:
        prior = state.code_runs.inference_admission(previous)
        if (
            prior is None
            or str(previous) in predecessors
            or prior.origin.input_message_id != admission.origin.input_message_id
            or prior.communication_origin != origin
        ):
            return None
        predecessors.add(str(previous))
        previous = prior.continued_from
    inputs = tuple(
        item
        for item in state.inbox.all_entries()
        if item.claimed_by is not None
        and item.claimed_by.kind is InputClaimKind.INFERENCE
        and item.claimed_by.consumer_id in predecessors
    )
    if (
        not inputs
        and admission.legacy_proof_message_id is not None
        and admission.origin.run_id is not None
    ):
        return tuple(
            item
            for item in state.inbox.all_entries()
            if _read_by_run(item, admission.origin.run_id)
        )
    if not inputs or (
        origin is not None
        and not any(
            item.source_message_id == origin.message_id
            and item.source_context_id == origin.source_context_id
            and item.channel_id == origin.channel_id
            for item in inputs
        )
    ):
        return None
    return inputs


def _inference_carried_on(
    state: ContextState, item: InboxEntry
) -> InferenceAdmission | None:
    """The Inference whose own work this input reports, when it reports one."""

    if item.name == CODE_RUN_SETTLED:
        settled = CodeRunSettlement.model_validate(item.body)
        return state.code_runs.admitted_inference_for_code_run(
            settled.claim.code_run_id
        )
    if item.name == CODE_RUN_STILL_RUNNING:
        reminder = CodeRunStillRunning.model_validate(item.body)
        return state.code_runs.admitted_inference_for_code_run(reminder.code_run_id)
    full = continued_inference(state, item.message_id)
    return (
        None
        if full is None
        else state.code_runs.inference_admission(full.inference_origin.operation_id)
    )


def _asking_inputs(
    state: ContextState, admission: InferenceAdmission
) -> tuple[RunCommunicationOrigin, tuple[InboxEntry, ...]] | None:
    """The message this work answers, and every input that asked for the work.

    A report of the Agent's own earlier work may lead to more of that work, so
    whoever asked for the work asks still, also beside a message.
    """

    origin: RunCommunicationOrigin | None = None
    asked: list[InboxEntry] = []
    seen: set[OperationId] = set()
    pending = deque((admission,))
    while pending:
        current = pending.popleft()
        if current.origin.operation_id in seen:
            continue
        seen.add(current.origin.operation_id)
        inputs = _inputs_read_by(state, current)
        if inputs is None:
            return None
        origin = origin or current.communication_origin
        for item in inputs:
            earlier = _inference_carried_on(state, item)
            if earlier is None:
                asked.append(item)
            else:
                pending.append(earlier)
    if origin is None or origin.source_context_id != state.record.context_id:
        return None
    return origin, tuple(asked)


@dataclass(frozen=True)
class _Request:
    """The message some work answers, and the conversations that asked for it."""

    message: PostedCommunicationMessage
    answering: EndpointId
    # None beside the conversations: an input that no conversation sent.
    asked_in: frozenset[ChannelId | None]
    inputs: tuple[InboxEntry, ...]


def _request(state: ContextState, asker: ApprovalAsker) -> _Request | None:
    """What asked for the work of this execution, when its inputs prove it."""

    context_id = state.record.context_id
    communication = state.communication
    admission = (
        state.code_runs.inference_admission(asker.operation_id)
        if isinstance(asker, ContextInferenceOrigin)
        else None
    )
    if admission is not None:
        if admission.origin != asker:
            return None
        asked = _asking_inputs(state, admission)
        if asked is None:
            return None
        origin, inputs = asked
        answering = admission.responsible_endpoint_id
        message = message_by_id(communication, origin.message_id)
        channel_id = origin.channel_id
    elif isinstance(asker, ContextInferenceOrigin):
        run_id = asker.run_id
        if run_id is None or run_position(state, run_id) is None:
            return None
        # A retained execution may predate explicit Inference admission.
        answering = context_endpoint_id(context_id)
        message = message_by_id(communication, asker.input_message_id)
        channel_id = None if message is None else message.channel_id
        inputs = tuple(
            item for item in state.inbox.all_entries() if _read_by_run(item, run_id)
        )
    else:
        run_id = asker
        run = run_by_id(state, run_id)
        origin = run.invocation.communication_origin
        if origin is None or origin.source_context_id != context_id:
            return None
        answering = run.responsible_endpoint_id
        message = message_by_id(communication, origin.message_id)
        channel_id = origin.channel_id
        inputs = tuple(
            item for item in state.inbox.all_entries() if _read_by_run(item, run_id)
        )
    if (
        message is None
        or message.channel_id != channel_id
        or message.origin is not None
        or message.code_run_id is not None
    ):
        return None
    # The notice that an earlier send ended asks for nothing.
    asking = tuple(
        item
        for item in inputs
        if item.name not in {DELIVERY_SUCCEEDED, DELIVERY_ABANDONED}
    )
    if any(item.source_context_id != context_id for item in asking):
        return None
    return _Request(
        message=message,
        answering=answering,
        asked_in=frozenset((message.channel_id, *(item.channel_id for item in asking))),
        inputs=asking,
    )


def _external_sender(
    state: ContextState, message: PostedCommunicationMessage, answering: EndpointId
) -> CommunicationEndpoint | None:
    """Who wrote this message, when a chat outside the Dashboard can be answered."""

    communication = state.communication
    channel_id = message.channel_id
    channel = channel_by_id(communication, channel_id)
    if channel is None or not channel.is_open:
        return None
    if not communication.is_member(channel_id, message.sender_endpoint_id):
        return None
    sender = communication.endpoint(message.sender_endpoint_id).endpoint
    descriptor = sender.descriptor
    if (
        not isinstance(descriptor, ImEndpointDescriptor)
        or descriptor.platform == DASHBOARD_PLATFORM
        or descriptor.owner_context_id != state.record.context_id
        or descriptor.profile_owner is None
        or descriptor.profile_id is None
        or not descriptor.session
        or descriptor.profile_id
        != gateway_profile_id(
            descriptor.profile_owner, descriptor.platform, descriptor.connection
        )
    ):
        return None
    # A session is routed to exactly one current Channel. Reattachment must
    # not send a private approval back to the old conversation.
    if tuple(
        member.channel_id
        for member in communication.memberships
        if member.endpoint_id == sender.endpoint_id
    ) != (channel_id,):
        return None
    if not communication.is_member(channel_id, answering):
        return None
    return sender


def requester_approval_source(
    state: ContextState, asker: ApprovalAsker
) -> tuple[ChannelId, CommunicationEndpoint] | None:
    """The one person's conversation that asked for this work, when it is proven."""

    request = _request(state, asker)
    if request is None or len(request.asked_in) != 1:
        return None
    sender = _external_sender(state, request.message, request.answering)
    return None if sender is None else (request.message.channel_id, sender)


def chats_sharing_a_request(
    state: ContextState, asker: ApprovalAsker
) -> tuple[tuple[ChannelId, CommunicationEndpoint], ...]:
    """The chats that asked for work which others may have asked for too.

    Its approval belongs to the Dashboard; these chats are told so.
    """

    request = _request(state, asker)
    if request is None or len(request.asked_in) == 1:
        return ()
    told: dict[ChannelId, CommunicationEndpoint] = {}
    for item in request.inputs:
        message = message_by_id(state.communication, item.source_message_id)
        if message is None or message.channel_id in told:
            continue
        sender = _external_sender(state, message, request.answering)
        if sender is not None:
            told[message.channel_id] = sender
    return tuple(told.items())


def approval_location(dashboard_base_url: str, context_id: ContextId) -> str:
    """Where a person finds the cards of this Context."""

    return (
        f"{dashboard_base_url.rstrip('/')}/dashboard/ui?"
        + urlencode(
            {"center": "work", "connection": "local", "context": str(context_id)}
        )
        if dashboard_base_url
        else f"Dashboard workspace {context_id}"
    )


def approval_review_notice(location: str, request_message_id: str) -> str:
    """What a chat that cannot collect an approval is told of it."""

    return (
        f"Review this request on its Dashboard card: {location}\n"
        f"Request: {request_message_id}\n"
    )


@dataclass(frozen=True)
class CurrentRequesterApprovalTargets:
    """Prepare only the authenticated user conversation that asked for this work."""

    configurations: ContextRuntimeQueries
    operations: IMOperationPort
    secret_backend: SecretOperationPort
    dashboard_base_url: str

    async def notices(
        self, state: ContextState, asker: ApprovalAsker, request_message_id: MessageId
    ) -> tuple[RequesterNotice, ...]:
        """What each chat that shares this work is told of its approval."""

        location = approval_location(self.dashboard_base_url, state.record.context_id)
        notices = []
        for channel_id, sender in chats_sharing_a_request(state, asker):
            target = await self._target(state, sender)
            if target is not None:
                notices.append(
                    RequesterNotice(
                        channel_id=channel_id,
                        target=target,
                        text=(
                            "Approval needed\n\n"
                            + approval_review_notice(location, request_message_id)
                            + "A chat reply does not grant authority."
                        ),
                    )
                )
        return tuple(notices)

    async def _target(
        self, state: ContextState, sender: CommunicationEndpoint
    ) -> DirectDeliveryTarget | None:
        """The current, authenticated account that reaches this person."""

        descriptor = sender.descriptor
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.profile_owner is None
            or descriptor.profile_id is None
            or descriptor.session is None
        ):
            raise ValueError("Canonical requester has no exact IM profile")
        configuration = await self.configurations.configuration_for_held(state)
        view = self.configurations.runtime_for(configuration)
        config_service = project_context_runtime_config(
            PluginName(descriptor.platform),
            configuration=configuration,
            registry=view.registry,
            secret_backend=self.secret_backend,
        )
        profiles = IMPluginConfig.model_validate(
            config_service.read_plugin_config_payload(descriptor.platform)
        )
        matches = tuple(
            profile
            for profile in profiles.profiles
            if profile.name == descriptor.connection and profile.enabled
        )
        if len(matches) != 1 or matches[0].account_identity is None:
            return None
        owner = resolve_im_profile_owner(
            config_service.read_plugin_config_value_sources(),
            name=descriptor.connection,
        )
        if owner != descriptor.profile_owner:
            return None
        try:
            identity = self.operations.bound_account_permission_identity(
                profile_id=descriptor.profile_id, owner=owner
            )
        except (LookupError, PermissionError):
            return None
        if identity != matches[0].account_identity:
            return None
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            platform=descriptor.platform,
            profile_name=descriptor.connection,
            account_identity=identity.principal,
            service_identity=identity.service,
        )
        return DirectDeliveryTarget(
            endpoint_id=sender.endpoint_id,
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider=descriptor.platform,
                chat_id=descriptor.session,
                profile_id=descriptor.profile_id,
                profile_owner=owner,
                binding=PreparedAccountDeliveryBinding(account=account),
            ),
        )

    async def prepare(
        self, state: ContextState, asker: ApprovalAsker, reader: CommunicationEndpoint
    ) -> PreparedRequesterApprovalRoute | None:
        selected = requester_approval_source(state, asker)
        if selected is None:
            return None
        channel_id, sender = selected
        target = await self._target(state, sender)
        if target is None:
            return None
        communication = state.communication
        if (
            not isinstance(reader.descriptor, ImEndpointDescriptor)
            or reader.descriptor.platform != DASHBOARD_PLATFORM
            or reader.descriptor.session is None
        ):
            raise ValueError("Approval reader must be its canonical Dashboard endpoint")
        members = tuple(
            sorted(
                {
                    *(
                        item.endpoint_id
                        for item in communication.memberships
                        if item.channel_id == channel_id
                    ),
                    reader.endpoint_id,
                }
            )
        )
        return PreparedRequesterApprovalRoute(
            channel_id=channel_id,
            targets=(
                target,
                DirectDeliveryTarget(
                    endpoint_id=reader.endpoint_id,
                    provider_target=ImDeliveryTarget(
                        kind=DeliveryTargetKind.IM,
                        provider=DASHBOARD_PLATFORM,
                        chat_id=reader.descriptor.session,
                        profile_id=None,
                        profile_owner=None,
                        binding=HostControlDeliveryBinding(),
                    ),
                ),
            ),
            members=members,
        )


def _read_by_run(item: InboxEntry, run_id: RunId) -> bool:
    """Whether a Run recorded before native execution read this input."""

    return (
        item.claimed_by is not None
        and item.claimed_by.kind is InputClaimKind.RUN
        and item.claimed_by.consumer_id == str(run_id)
    )
