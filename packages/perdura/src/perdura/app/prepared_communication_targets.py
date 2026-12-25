"""Prepare canonical Channel authority and immutable external delivery targets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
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
from perdura.app.outside_conversations import RequesterConversation
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.secret_operations import SecretOperationPort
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
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InstanceId,
    MessageId,
    PluginName,
    SecretRevision,
)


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


def context_secret_revisions(state: ContextNow) -> dict[str, SecretRevision]:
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


class RequesterApprovalTargets(Protocol):
    async def prepare(
        self,
        now: ContextNow,
        asked: RequesterConversation,
        reader: CommunicationEndpoint,
    ) -> PreparedRequesterApprovalRoute | None: ...

    async def notices(
        self,
        now: ContextNow,
        chats: tuple[RequesterConversation, ...],
        request_message_id: MessageId,
    ) -> tuple[RequesterNotice, ...]: ...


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
        self,
        now: ContextNow,
        chats: tuple[RequesterConversation, ...],
        request_message_id: MessageId,
    ) -> tuple[RequesterNotice, ...]:
        """What each chat that shares this work is told of its approval."""

        location = approval_location(self.dashboard_base_url, now.record.context_id)
        notices = []
        for chat in chats:
            target = await self._target(now, chat.person)
            if target is not None:
                notices.append(
                    RequesterNotice(
                        channel_id=chat.channel_id,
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
        self, now: ContextNow, person: CommunicationEndpoint
    ) -> DirectDeliveryTarget | None:
        """The current, authenticated account that reaches this person."""

        descriptor = person.descriptor
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.profile_owner is None
            or descriptor.profile_id is None
            or descriptor.session is None
        ):
            raise ValueError("Canonical requester has no exact IM profile")
        configuration = await self.configurations.configuration_for_held(now)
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
            endpoint_id=person.endpoint_id,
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
        self,
        now: ContextNow,
        asked: RequesterConversation,
        reader: CommunicationEndpoint,
    ) -> PreparedRequesterApprovalRoute | None:
        target = await self._target(now, asked.person)
        if target is None:
            return None
        if (
            not isinstance(reader.descriptor, ImEndpointDescriptor)
            or reader.descriptor.platform != DASHBOARD_PLATFORM
            or reader.descriptor.session is None
        ):
            raise ValueError("Approval reader must be its canonical Dashboard endpoint")
        return PreparedRequesterApprovalRoute(
            channel_id=asked.channel_id,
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
            members=tuple(sorted({*asked.members, reader.endpoint_id})),
        )
