"""The authorities that each answer for one durable Handle type.

Each authority reads the row that owns its object and reports both
that object's own facts and the Handle states its capabilities give it. They live
apart from the recovery plan so that adding a durable Handle type touches one
authority rather than the planner.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.interaction_intent import INTERACTION_REQUEST_HANDLE_TYPES
from perdura.abi.plugin.interaction_protocol import InteractionIntent
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.context.events.registration import subscription_handle_row
from perdura.kernel.context.events.subscription_reads import readable_subscription
from perdura.kernel.context.observation_rows import (
    ContextObservationMessages,
    context_read_observation,
    with_recorded_result,
)
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import (
    CHANNEL,
    DELEGATION,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
)
from perdura.kernel.context.work.projection import (
    delegated_handle_data,
    work_item_handle_data,
)
from perdura.kernel.delivery.send_rows import (
    sends_of,
    shown_on_dashboard,
    unreached_author,
)
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    ContextId,
)
from pydantic import BaseModel, ConfigDict

WORK_ITEM_HANDLE_TYPE = "WorkItemHandle"
CONTEXT_HANDLE_TYPE = "AgentHandle"
EVENT_SUBSCRIPTION_HANDLE_TYPE = "EventSubscriptionHandle"
COMMUNICATION_MESSAGE_HANDLE_TYPE = "CommunicationMessageHandle"
CHANNEL_HANDLE_TYPE = "ChannelHandle"
IM_SESSION_HANDLE_TYPE = "IMSessionHandle"
CODE_HANDLE_TYPE = "CodeHandle"
WEB_SEARCH_HANDLE_TYPE = "WebSearchHandle"
WEB_REQUEST_HANDLE_TYPE = "WebRequestHandle"
WEB_DOWNLOAD_HANDLE_TYPE = "WebDownloadHandle"
EMAIL_CONNECT_HANDLE_TYPE = "EmailConnectHandle"
IM_SETUP_HANDLE_TYPE = "IMSetupHandle"
IM_ACTIVATION_HANDLE_TYPE = "IMActivationHandle"
BROWSER_WAIT_HANDLE_TYPE = "BrowserWaitHandle"

OPERATION_HANDLE_TYPES = frozenset(
    {
        CODE_HANDLE_TYPE,
        WEB_SEARCH_HANDLE_TYPE,
        WEB_REQUEST_HANDLE_TYPE,
        WEB_DOWNLOAD_HANDLE_TYPE,
        EMAIL_CONNECT_HANDLE_TYPE,
        IM_SETUP_HANDLE_TYPE,
        IM_ACTIVATION_HANDLE_TYPE,
        BROWSER_WAIT_HANDLE_TYPE,
    }
)
CHANNEL_HANDLE_TYPES = frozenset({CHANNEL_HANDLE_TYPE, IM_SESSION_HANDLE_TYPE})
_INTERACTION_INTENT_BY_HANDLE_TYPE: Mapping[str, InteractionIntent] = {
    handle_type: intent
    for intent, handle_type in INTERACTION_REQUEST_HANDLE_TYPES.items()
}


class DurableControlObservation(BaseModel):
    """One kernel-observed Handle state: its current fields and its states."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: JsonObject
    refresh_details: bool = False
    states: HandleStates = HandleStates()


class DurableControlAuthority(Protocol):
    """Read one durable Handle's current state from the kernel that owns it."""

    async def observe(
        self,
        identity: Mapping[str, JsonValue],
    ) -> DurableControlObservation | None:
        """Return the current state, or ``None`` when the kernel lost the object."""
        ...


@runtime_checkable
class HeldObjectAuthority(Protocol):
    """Say whether a host-resident driver still holds one object.

    Reading the driver's own table assigns no owner and starts no call into
    the process, browser or server it drives. The same Context identity
    authorizes observation after a Python residency or execution is replaced.
    """

    @property
    def held_handle_types(self) -> frozenset[str]:
        """The Handle types whose identities this driver can answer for."""
        ...

    def holds(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> bool:
        """Return whether this driver holds *identity* for *context_id* right now."""
        ...

    def recorded_end(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> SessionState | None:
        """Why this identity is no longer held, or ``None`` if unrecorded.

        A Host close records ``closed``. A process or transport that died
        without that record records ``crashed``. The first record wins.
        """
        ...


@runtime_checkable
class HeldSessionAuthority(Protocol):
    """List and close the sessions a host-resident driver holds for one Context.

    Both are acts on the driver's own table. ``held_by`` is a read of it and
    starts no call into the process, browser or server the driver drives. The
    driver, not the sandbox that received a Handle, is the authority for what
    is open: a session the Task's namespace no longer references is closed by
    asking the driver what it holds and comparing.
    """

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
        """Return every session this driver holds for *context_id*."""
        ...

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        """Close one session ``held_by`` returned for the same Context."""
        ...


class ResourceAuthorityIndex(Protocol):
    """Find the owner on a binding chain whose driver owns one Handle type.

    A driver is contributed by the scope that bound its package, so two scopes
    may each hold their own instance with their own external objects. Asking a
    flat, scope-less table would let one instance answer for objects it never
    issued, and a driver truthfully answering "I do not hold this" is reported
    as gone — which ``perdura.abi.tool.handle_status`` forbids for a reference
    that may still be live.
    """

    def resolve_held_object_authority(
        self,
        handle_type: str,
        *,
        chain: ContributionOwnerChain,
    ) -> HeldObjectAuthority | None:
        """Return the nearest bound owner's driver that holds *handle_type*."""
        ...

    def session_authorities(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[HeldSessionAuthority, ...]:
        """Return every driver on *chain* that lists the sessions a Context holds."""
        ...


def observe_work_item_handle(
    rows: RowReader, work_item_id: str
) -> DurableControlObservation | None:
    """The owner holds the WorkItem and the delegator holds its delegation."""

    try:
        item = rows.get(WORK_ITEM, work_item_id)
        if item is not None:
            return DurableControlObservation(
                refresh_details=True, data=work_item_handle_data(rows, item)
            )
        delegation = next(iter(rows.where(DELEGATION, "work_item", work_item_id)), None)
    except StoredRowInvalid:
        # A damaged delegation must not prevent the next Step from starting.
        return DurableControlObservation(
            data={"work_item_id": work_item_id},
            states=HandleStates(reference=ReferenceState.UNKNOWN),
        )
    if delegation is None:
        return None
    return DurableControlObservation(
        refresh_details=True, data=delegated_handle_data(delegation)
    )


@dataclass(frozen=True)
class WorkItemAuthority:
    """Resolve a WorkItemHandle from the caller's work and delegations."""

    reader: ContextReads
    context_id: ContextId

    async def observe(
        self,
        identity: Mapping[str, JsonValue],
    ) -> DurableControlObservation | None:
        raw_id = identity.get("work_item_id")
        if not isinstance(raw_id, str) or not raw_id:
            raise ValueError(
                "WorkItemAuthority.observe: identity carries no work_item_id; "
                f"context_id={self.context_id!r} identity={dict(identity)!r}"
            )
        return await self.reader.read(
            self.context_id, lambda rows: observe_work_item_handle(rows, raw_id)
        )


@dataclass(frozen=True)
class ContextAuthority:
    """The Context's own record answers for a AgentHandle; a deleted one is gone."""

    reader: ContextReads
    messages: ContextObservationMessages

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        context_id = identity.get("context_id")
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("AgentHandle requires its exact Context identity")
        try:
            observed = await self.reader.read(
                ContextId(context_id), context_read_observation
            )
        except ContextDeletedError:
            return None
        observation = await with_recorded_result(observed, self.messages)
        return DurableControlObservation(
            refresh_details=True,
            data=observation.model_dump(mode="json"),
            # An Agent has no result of its own: work it was handed ends on
            # its WorkItem.
            states=HandleStates(),
        )


def observe_operation_handle(
    rows: RowReader,
    operation_id: str,
    *,
    identity: Mapping[str, JsonValue],
) -> DurableControlObservation | None:
    """Read one operation-backed Handle's current state from Context rows."""

    data = {str(key): value for key, value in identity.items()}
    try:
        operation = rows.get(OPERATION, operation_id)
    except StoredRowInvalid:
        # Whoever awaits this Handle reads what is wrong with its record.
        return DurableControlObservation(
            data=data, states=HandleStates(reference=ReferenceState.UNKNOWN)
        )
    if operation is None:
        return None
    return DurableControlObservation(
        data=data,
        states=HandleStates(
            result=result_state_for_operation_outcome(operation.outcome)
        ),
    )


@dataclass(frozen=True)
class OperationAuthority:
    """The Operation's own record answers for one operation-backed Handle."""

    reader: ContextReads
    context_id: ContextId

    async def observe(
        self,
        identity: Mapping[str, JsonValue],
    ) -> DurableControlObservation | None:
        raw_id = identity.get("operation_id")
        if not isinstance(raw_id, str) or not raw_id:
            raise ValueError(
                "OperationAuthority.observe: identity carries no operation_id; "
                f"context_id={self.context_id!r} identity={dict(identity)!r}"
            )
        return await self.reader.read(
            self.context_id,
            lambda rows: observe_operation_handle(rows, raw_id, identity=identity),
        )


def observe_communication_message_handle(
    rows: RowReader, message_id: str
) -> DurableControlObservation | None:
    """Read one CommunicationMessageHandle's current state from Context rows."""

    message = rows.get(MESSAGE, message_id)
    if message is None:
        return None
    content = message.content
    deliveries = [send.progress for send in sends_of(rows, message.message_id)]
    if shown_on_dashboard(rows, message.message_id):
        deliveries.append("succeeded")
    if (unreached := unreached_author(rows, message)) is not None:
        deliveries.append(f"failed: {unreached}")
    return DurableControlObservation(
        refresh_details=True,
        data={
            "message_id": message_id,
            "text": content.text
            if isinstance(content, TextMessageContent)
            else content.kind.value,
            "replies": len(rows.where(MESSAGE, "reply_to", message_id)),
            "delivery": ", ".join(dict.fromkeys(deliveries)) or "committed",
        },
    )


@dataclass(frozen=True)
class CommunicationMessageAuthority:
    """A message's retained content, replies and delivery status."""

    reader: ContextReads
    context_id: ContextId

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        raw_id = identity.get("message_id")
        if not isinstance(raw_id, str):
            return None
        return await self.reader.read(
            self.context_id,
            lambda rows: observe_communication_message_handle(rows, raw_id),
        )


def observe_event_subscription_handle(
    rows: RowReader, subscription_id: str
) -> DurableControlObservation | None:
    """Read one EventSubscriptionHandle's current state from Context rows."""

    found = readable_subscription(rows, subscription_id)
    if found is None:
        return None
    return DurableControlObservation(
        refresh_details=True,
        data=subscription_handle_row(rows, found),
    )


@dataclass(frozen=True)
class EventSubscriptionAuthority:
    """The subscription's own record answers for one EventSubscriptionHandle."""

    reader: ContextReads
    context_id: ContextId

    async def observe(
        self,
        identity: Mapping[str, JsonValue],
    ) -> DurableControlObservation | None:
        raw_id = identity.get("subscription_id")
        if not isinstance(raw_id, str) or not raw_id:
            raise ValueError(
                "EventSubscriptionAuthority.observe: identity carries no "
                f"subscription_id; context_id={self.context_id!r} "
                f"identity={dict(identity)!r}"
            )
        return await self.reader.read(
            self.context_id,
            lambda rows: observe_event_subscription_handle(rows, raw_id),
        )


def observe_interaction_request_handle(
    rows: RowReader, message_id: str, *, intent: InteractionIntent
) -> DurableControlObservation | None:
    """Read one interaction request Handle's current state from Context rows."""

    card = rows.get(MESSAGE, message_id)
    if (
        card is None
        or not isinstance(card.content, InteractionRequestContent)
        or card.content.request.intent is not intent
    ):
        return None
    # A card that reached nobody is not waited for: its await says so.
    # One chat that shows it, or still may, is enough for an answer.
    sends = sends_of(rows, card.message_id)
    ended = response_to(rows, card.message_id) is not None or (
        bool(sends) and all(send.settled and not send.delivered for send in sends)
    )
    return DurableControlObservation(
        data={"message_id": message_id},
        states=HandleStates(
            result=ResultState.COMPLETED if ended else ResultState.PENDING
        ),
    )


@dataclass(frozen=True)
class InteractionRequestAuthority:
    """The card and its answer decide what one interaction request reads.

    One authority per interaction intent: a request Handle type names one
    intent, so a request Message of another intent is not that Handle's object.
    """

    reader: ContextReads
    context_id: ContextId
    intent: InteractionIntent

    async def observe(
        self,
        identity: Mapping[str, JsonValue],
    ) -> DurableControlObservation | None:
        raw_id = identity.get("message_id")
        if not isinstance(raw_id, str) or not raw_id:
            raise ValueError(
                "InteractionRequestAuthority.observe: identity carries no "
                f"message_id; context_id={self.context_id!r} identity={dict(identity)!r}"
            )
        return await self.reader.read(
            self.context_id,
            lambda rows: observe_interaction_request_handle(
                rows, raw_id, intent=self.intent
            ),
        )


def observe_channel_handle(
    rows: RowReader, channel_id: str
) -> DurableControlObservation | None:
    """Read one ChannelHandle's current state from Context rows."""

    channel = rows.get(CHANNEL, channel_id)
    if channel is None:
        return None
    return DurableControlObservation(
        refresh_details=True,
        data={
            "channel_id": channel_id,
            "name": str(channel.definition.name),
            "open": channel.is_open,
        },
    )


def observe_context_handle_rows(
    rows: RowReader,
    handle_type: str,
    identity: Mapping[str, JsonValue],
) -> tuple[bool, DurableControlObservation | None]:
    """Observe one Context-local durable Handle from rows by Handle type.

    Returns ``(True, observation)`` when this Handle type has a Context-row
    authority here (``None`` means the object is gone), or ``(False, None)``
    when no Context-row authority owns ``handle_type``.
    """

    if handle_type == WORK_ITEM_HANDLE_TYPE:
        raw_id = identity.get("work_item_id")
        return (
            True,
            observe_work_item_handle(rows, raw_id)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    if handle_type in OPERATION_HANDLE_TYPES:
        raw_id = identity.get("operation_id")
        return (
            True,
            observe_operation_handle(rows, raw_id, identity=identity)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    if handle_type == COMMUNICATION_MESSAGE_HANDLE_TYPE:
        raw_id = identity.get("message_id")
        return (
            True,
            observe_communication_message_handle(rows, raw_id)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    if handle_type == EVENT_SUBSCRIPTION_HANDLE_TYPE:
        raw_id = identity.get("subscription_id")
        return (
            True,
            observe_event_subscription_handle(rows, raw_id)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    if (intent := _INTERACTION_INTENT_BY_HANDLE_TYPE.get(handle_type)) is not None:
        raw_id = identity.get("message_id")
        return (
            True,
            observe_interaction_request_handle(rows, raw_id, intent=intent)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    if handle_type in CHANNEL_HANDLE_TYPES:
        raw_id = identity.get("channel_id")
        return (
            True,
            observe_channel_handle(rows, raw_id)
            if isinstance(raw_id, str) and raw_id
            else None,
        )
    return False, None
