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
from perdura.abi.plugin.interaction_protocol import InteractionIntent
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.handle_status import (
    HandleStates,
    ResultState,
    SessionState,
)
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.context.events.registration import subscription_handle_row
from perdura.kernel.context.observation_rows import (
    ContextObservationMessages,
    context_read_observation,
    with_recorded_result,
)
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import MESSAGE, OPERATION, SUBSCRIPTION, WORK_ITEM
from perdura.kernel.context.work.projection import work_item_handle_data
from perdura.kernel.delivery.send_rows import sends_of, shown_on_dashboard
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    ContextId,
)
from pydantic import BaseModel, ConfigDict

WORK_ITEM_HANDLE_TYPE = "WorkItemHandle"
CONTEXT_HANDLE_TYPE = "AgentHandle"
EVENT_SUBSCRIPTION_HANDLE_TYPE = "EventSubscriptionHandle"
CODE_HANDLE_TYPE = "CodeHandle"
WEB_SEARCH_HANDLE_TYPE = "WebSearchHandle"
WEB_REQUEST_HANDLE_TYPE = "WebRequestHandle"
EMAIL_CONNECT_HANDLE_TYPE = "EmailConnectHandle"
IM_SETUP_HANDLE_TYPE = "IMSetupHandle"
IM_ACTIVATION_HANDLE_TYPE = "IMActivationHandle"
BROWSER_WAIT_HANDLE_TYPE = "BrowserWaitHandle"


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


@dataclass(frozen=True)
class WorkItemAuthority:
    """The WorkItem's own record answers for one WorkItemHandle."""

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

        def current(rows: RowReader) -> DurableControlObservation | None:
            item = rows.get(WORK_ITEM, raw_id)
            if item is None:
                return None
            return DurableControlObservation(
                refresh_details=True, data=work_item_handle_data(rows, item)
            )

        return await self.reader.read(self.context_id, current)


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
        operation = await self.reader.read(
            self.context_id, lambda rows: rows.get(OPERATION, raw_id)
        )
        if operation is None:
            return None
        return DurableControlObservation(
            data={str(key): value for key, value in identity.items()},
            states=HandleStates(
                result=result_state_for_operation_outcome(operation.outcome)
            ),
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

        def current(rows: RowReader) -> DurableControlObservation | None:
            message = rows.get(MESSAGE, raw_id)
            if message is None:
                return None
            content = message.content
            deliveries = [send.progress for send in sends_of(rows, message.message_id)]
            if shown_on_dashboard(rows, message.message_id):
                deliveries.append("succeeded")
            return DurableControlObservation(
                refresh_details=True,
                data={
                    "message_id": raw_id,
                    "text": content.text
                    if isinstance(content, TextMessageContent)
                    else content.kind.value,
                    "replies": len(rows.where(MESSAGE, "reply_to", raw_id)),
                    "delivery": ", ".join(dict.fromkeys(deliveries)) or "committed",
                },
            )

        return await self.reader.read(self.context_id, current)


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
        found = await self.reader.read(
            self.context_id, lambda rows: rows.get(SUBSCRIPTION, raw_id)
        )
        if found is None:
            return None
        return DurableControlObservation(
            refresh_details=True,
            data=subscription_handle_row(found),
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

        def current(rows: RowReader) -> DurableControlObservation | None:
            card = rows.get(MESSAGE, raw_id)
            if (
                card is None
                or not isinstance(card.content, InteractionRequestContent)
                or card.content.request.intent is not self.intent
            ):
                return None
            # A card that reached nobody is not waited for: its await says so.
            # One chat that shows it, or still may, is enough for an answer.
            sends = sends_of(rows, card.message_id)
            ended = response_to(rows, card.message_id) is not None or (
                bool(sends)
                and all(send.settled and not send.delivered for send in sends)
            )
            return DurableControlObservation(
                data={"message_id": raw_id},
                states=HandleStates(
                    result=ResultState.COMPLETED if ended else ResultState.PENDING
                ),
            )

        return await self.reader.read(self.context_id, current)
