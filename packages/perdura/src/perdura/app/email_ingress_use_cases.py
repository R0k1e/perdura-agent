"""Where one watched mail goes, decided by the binding that owns its folder."""

from __future__ import annotations

from typing import Protocol

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.email import (
    EmailBinding,
    RefusedEmail,
    WatchedEmail,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressRuntime,
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.app.refused_inputs import RefusedInputs
from perdura.app.source_supervision import state_source_failure
from perdura.kernel.communication.channel_rows import operator_channel
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.instance.rows import InstanceRows
from perdura.primitive.identities import ChannelId, ContextId


class EmailIngressRuntime(CommunicationIngressRuntime, ContextReads, Protocol):
    @property
    def state(self) -> InstanceRows: ...


class EmailInboundService:
    """Deliver watched mail to the Context that attached the folder it arrived in.

    IM routes by Endpoint membership because an IM Endpoint *is* the
    conversation. A mailbox is not: the Endpoint is whoever wrote in, so the
    first message from a new correspondent would route nowhere — precisely the
    case a monitored mailbox exists for. The binding says which Context owns the
    folder, and that Context's operator Channel is where its email conversation
    already lives, outbound included.
    """

    def __init__(
        self,
        runtime: EmailIngressRuntime,
        *,
        refused_inputs: RefusedInputs | None = None,
    ) -> None:
        self._runtime = runtime
        self._refused_inputs = refused_inputs

    async def deliver(
        self,
        *,
        connection_id: str,
        connection_name: str,
        event: WatchedEmail,
    ) -> bool:
        """Commit one watched message, or tell its Context why it cannot."""

        connections = tuple(
            connection
            for connection in self._runtime.state.gateways.email_connections
            if str(connection.connection_id) == connection_id
            and connection.name == connection_name
        )
        if len(connections) != 1:
            raise ValueError("Inbound Email connection has no exact canonical owner")
        connection = connections[0]
        binding = self._binding(connection_id, event.folder)
        if binding is None:
            return False
        if binding.owner_context_id != connection.execution.context_id:
            raise ValueError("Email binding has a different Context owner")
        destination = await self._destination(binding)
        if destination is None:
            return False
        context_id, channel_id = destination
        profile = GatewayProfile(
            profile_id=gateway_profile_id(connection.owner, "email", connection_name),
            owner=connection.owner,
            platform="email",
            connection_name=connection_name,
        )
        if isinstance(event, RefusedEmail):
            await self._state_refusal(
                profile, context_id, event, sender=event.sender, reason=event.reason
            )
            return True
        envelope = normalize_email_event(
            profile,
            event,
            occurred_at=self._runtime.command_time(),
        )
        try:
            await CommunicationIngressService(
                self._runtime,
                approval_grants=None,
                always_allow=None,
                refused_inputs=self._refused_inputs,
            ).ingest_bound(
                envelope,
                context_id=context_id,
                channel_id=channel_id,
            )
        except InboundEventRefused as refusal:
            logger.warning("[email-ingress] mail refused: {}", refusal.detail)
            # A Context whose records do not read hears nothing; the refused
            # input was stated for it instead.
            if not isinstance(refusal.__cause__, ContextRuntimeUnavailableError):
                await self._state_refusal(
                    profile,
                    context_id,
                    event,
                    sender=event.sender.address,
                    reason=str(refusal.__cause__ or refusal.detail),
                )
        return True

    async def _state_refusal(
        self,
        profile: GatewayProfile,
        context_id: ContextId,
        event: WatchedEmail,
        *,
        sender: str,
        reason: str,
    ) -> None:
        titled = f", subject {event.subject!r}" if event.subject else ""
        await state_source_failure(
            self._runtime,
            context_id=context_id,
            source=SourceIdentity(kind=SourceKind.EMAIL, name=profile.connection_name),
            handling=SourceHandling.ITEM_REFUSED,
            occurrence="\0".join(
                (
                    str(profile.profile_id),
                    event.folder,
                    event.uidvalidity,
                    event.imap_uid,
                )
            ),
            item=f"imap_uid {event.imap_uid} in {event.folder}, from "
            f"{sender or 'a sender that cannot be read'}{titled}",
            reason=f"It was not taken in and stays in the mailbox: {reason}",
        )

    def _binding(self, connection_id: str, folder: str) -> EmailBinding | None:
        matches = tuple(
            binding
            for binding in self._runtime.state.gateways.email_bindings
            if str(binding.connection_id) == connection_id and binding.folder == folder
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Inbound Email folder has ambiguous canonical bindings")
        logger.warning(
            "[email-ingress] no single owner connection_id={!r} folder={!r} "
            "imap_uid_owner_count={} ",
            connection_id,
            folder,
            len(matches),
        )
        return None

    async def _destination(
        self, binding: EmailBinding
    ) -> tuple[ContextId, ChannelId] | None:
        context_id = binding.owner_context_id
        if context_id not in self._runtime.context_ids():
            raise RuntimeError("Inbound Email owning Context is unavailable")
        is_open, channel = await self._runtime.read(
            context_id,
            lambda rows: (
                rows.context.lifecycle is ContextLifecycle.OPEN,
                operator_channel(rows, context_id),
            ),
        )
        if not is_open:
            return None
        if channel is None:
            raise RuntimeError("Inbound Email owning Context has no operator channel")
        return context_id, channel.definition.channel_id


__all__ = [
    "EmailInboundService",
    "EmailIngressRuntime",
]
