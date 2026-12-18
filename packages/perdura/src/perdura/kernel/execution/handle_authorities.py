"""The Job-state authorities that answer for one durable Handle each.

Each authority reads the kernel state that owns its object and reports both
that object's own facts and the Handle states its capabilities give it. They live
apart from the recovery plan so that adding a durable Handle type touches one
authority rather than the planner.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.context import ContextGoalStatus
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
from perdura.kernel.communication.messages import ImDeliveryTarget
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.goal_status import context_goal_status
from perdura.kernel.context.observation import (
    ContextObservationMessages,
    context_read_observation,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work_ref_locations import work_ref_locations
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    RunId,
    WorkItemId,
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

# The Handle types no authority answers for at a Step's start, so their states
# stay what the sandbox reported. A Channel and a Message are Job communication
# state, an email account and an IM profile or session are Instance bindings,
# an email message lives on its mail server, and `me.packages` (PackagesHandle)
# is its Context's environment, whose commands each answer through their own
# PackageHandle; none has an in-process authority on a Job's Step path. A type
# leaves this set when a resolver for it is added behind the state source.
LOCAL_STATE_HANDLE_TYPES = frozenset(
    {
        "ChannelHandle",
        "IMConfiguredProfileHandle",
        "IMSessionHandle",
        "PackagesHandle",
    }
)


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
class RunResourceAuthority(Protocol):
    """List and close the sessions a host-resident driver holds for one Task.

    Both are acts on the driver's own table. ``held_by`` is a read of it and
    starts no call into the process, browser or server the driver drives. The
    driver, not the sandbox that received a Handle, is the authority for what
    is open: a session the Task's namespace no longer references is closed by
    asking the driver what it holds and comparing.
    """

    def held_by(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[HeldResource, ...]:
        """Return every session this driver holds that *run_id* owns."""
        ...

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId, run_id: RunId
    ) -> None:
        """Close one session ``held_by`` returned for the same Task."""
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

    def run_resource_authorities(
        self,
        *,
        chain: ContributionOwnerChain,
    ) -> tuple[RunResourceAuthority, ...]:
        """Return every driver on *chain* that lists the sessions a Task holds."""
        ...


class ContextStateReader(Protocol):
    """Read-only access to one Job's committed actor state."""

    def resident_state(self, context_id: ContextId) -> ContextState: ...


@dataclass(frozen=True)
class WorkItemAuthority:
    """The Job WorkState is the authority for one WorkItemHandle.

    ``user_timezone`` is the Task's effective timezone, carried so the wait a
    re-observed Handle reports states an ISO timestamp rather than the raw
    epoch value the registration stores.
    """

    reader: ContextStateReader
    context_id: ContextId
    user_timezone: str | None = None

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
        snapshot = self.reader.resident_state(self.context_id)
        work = snapshot.work
        work_item_id = WorkItemId(raw_id)
        if work.get(work_item_id) is None:
            return None
        item = work.require(work_item_id)
        return DurableControlObservation(
            refresh_details=True,
            data=project_work_item_handle_data(
                work,
                work_item_id,
                user_timezone=self.user_timezone,
                ref_locations=work_ref_locations(
                    snapshot,
                    (ref.message_id for ref in item.refs if ref.message_id),
                ),
                operations=snapshot.operations,
                results=snapshot.results,
            ),
        )


@dataclass(frozen=True)
class ContextAuthority:
    """The Context's own record answers for a AgentHandle; a deleted one is gone."""

    reader: ContextStateReader
    messages: ContextObservationMessages

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        context_id = identity.get("context_id")
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("AgentHandle requires its exact Context identity")
        try:
            state = self.reader.resident_state(ContextId(context_id))
            record = state.record
        except ContextDeletedError:
            return None
        # The observation reads current partitions only, so observing a
        # Context loads none of its history.
        observation = await context_read_observation(state, self.messages)
        return DurableControlObservation(
            refresh_details=True,
            data={
                **observation.model_dump(mode="json"),
                "operation_id": None
                if record.goal_signature.creator is None
                else record.goal_signature.creator.operation_id,
            },
            states=HandleStates(
                result=ResultState.PENDING
                if context_goal_status(state) is ContextGoalStatus.PENDING
                else ResultState.COMPLETED
            ),
        )


@dataclass(frozen=True)
class OperationAuthority:
    """The Job operation ledger is the authority for one operation-backed Handle."""

    reader: ContextStateReader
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
        operation = self.reader.resident_state(self.context_id).operations.get(
            OperationId(raw_id)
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

    reader: ContextStateReader
    context_id: ContextId

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        raw_id = identity.get("message_id")
        if not isinstance(raw_id, str):
            return None
        state = self.reader.resident_state(self.context_id)
        message = message_by_id(state.communication, MessageId(raw_id))
        if message is None:
            return None
        content = message.content
        text = (
            content.text
            if isinstance(content, TextMessageContent)
            else content.kind.value
        )
        deliveries = tuple(
            record.phase.value
            for record in state.delivery.deliveries
            if record.message_id == message.message_id
        )
        return DurableControlObservation(
            refresh_details=True,
            data={
                "message_id": raw_id,
                "text": text,
                "replies": sum(
                    item.reply_to == message.message_id
                    for item in state.communication.messages
                ),
                "delivery": ", ".join(dict.fromkeys(deliveries))
                if deliveries
                else "committed",
            },
        )


@dataclass(frozen=True)
class EventSubscriptionAuthority:
    """The Job EventState is the authority for one EventSubscriptionHandle."""

    reader: ContextStateReader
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
        records = self.reader.resident_state(self.context_id).events.subscriptions
        found = next(
            (
                record
                for record in records
                if str(record.subscription.subscription_id) == raw_id
            ),
            None,
        )
        if found is None:
            return None
        subscription = found.subscription
        return DurableControlObservation(
            refresh_details=True,
            data={
                "status": found.status.value,
                "fire_count": found.fire_count,
                "subscription_id": raw_id,
                "source": subscription.source.model_dump(mode="json"),
                "action": None
                if subscription.action is None
                else subscription.action.model_dump(mode="json"),
                "notify": subscription.notify.value,
            },
        )


def _interaction_request_result_state(
    *,
    answered: bool,
    delivery_phases: tuple[DeliveryPhase, ...],
) -> ResultState:
    """Report whether one interaction request has an answer to read.

    An abandoned delivery is an ending the reference reports faithfully through
    ``await``, which raises ``InteractionDeliveryFailed`` - a result rather than
    a breakage, and therefore completed rather than cancelled.
    """

    if answered:
        return ResultState.COMPLETED
    if not delivery_phases:
        return ResultState.PENDING
    if delivery_phases[0] is DeliveryPhase.ABANDONED:
        return ResultState.COMPLETED
    return ResultState.PENDING


@dataclass(frozen=True)
class InteractionRequestAuthority:
    """The Job communication and delivery folds own one interaction request.

    One authority per interaction intent: a request Handle type names one
    intent, so a request Message of another intent is not that Handle's object.
    """

    reader: ContextStateReader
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
        request_message_id = MessageId(raw_id)
        state = self.reader.resident_state(self.context_id)
        request = message_by_id(state.communication, request_message_id)
        if request is None or not isinstance(
            request.content, InteractionRequestContent
        ):
            return None
        if request.content.request.intent is not self.intent:
            return None
        records = tuple(
            record
            for record in state.delivery.deliveries
            if record.message_id == request_message_id
            and not (
                isinstance(record.provider_target, ImDeliveryTarget)
                and record.provider_target.provider == "dashboard"
            )
        )
        if len(records) > 1:
            raise ValueError(
                "InteractionRequestAuthority.observe: one interaction request "
                "carries more than one provider delivery record, so which "
                "delivery governs its answer cannot be decided; "
                f"context_id={self.context_id!r} request_message_id={raw_id!r} "
                f"delivery_ids={[record.delivery_id for record in records]!r} "
                f"phases={[record.phase.value for record in records]!r}"
            )
        return DurableControlObservation(
            data={"message_id": raw_id},
            states=HandleStates(
                result=_interaction_request_result_state(
                    answered=(
                        state.communication.interaction_response_for(request_message_id)
                        is not None
                    ),
                    delivery_phases=tuple(record.phase for record in records),
                )
            ),
        )
