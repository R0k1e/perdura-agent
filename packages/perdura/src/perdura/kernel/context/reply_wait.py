"""Whether an idle Agent waits for nothing but a person's answer.

The one rule every Dashboard surface reads an idle Agent from. A native Agent
waits only for a reply when nothing of it runs or is queued, it holds no Event
subscription it registered and no unsettled Operation, it has open work, and
every open WorkItem declares that it waits for a message or card of this
Context that a person answers. An Agent with no open work waits for nothing.
A retained Step-era Run keeps its own rule: it is parked and no Run of it is
active or paused.
"""

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.events import EventSubscriptionOrigin, EventSubscriptionStatus
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import members_for_channel, message_by_id
from perdura.kernel.context.inference_reading import (
    historical_open_runs,
    historical_runs,
    inference_read_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkItemRecord, WorkWaitKind
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.endpoint_identity import EndpointKind
from perdura.primitive.identities import MessageId

_ACTIVE_OR_PAUSED_PHASES = frozenset(
    {
        RunPhase.QUEUED,
        RunPhase.RUNNING,
        RunPhase.PAUSING,
        RunPhase.PAUSED,
        RunPhase.CANCELLING,
    }
)


def waits_only_for_reply(state: ContextState) -> bool:
    """Whether the Agent is idle with nothing to await but a person's answer."""

    code_runs = state.code_runs
    if (
        code_runs.active_inference() is not None
        or code_runs.pending
        or code_runs.running
    ):
        return False
    if historical_open_runs(state):
        phases = {run.phase for run in historical_runs(state)}
        if RunPhase.WAITING not in phases or phases & _ACTIVE_OR_PAUSED_PHASES:
            return False
    else:
        open_items = tuple(
            item for item in state.work.items if not item.phase.is_terminal
        )
        if (
            not open_items
            or any(
                fact.phase not in SETTLED_RUN_PHASES
                for fact in inference_read_facts(state)
            )
            or not all(_awaits_a_person(state, item) for item in open_items)
        ):
            return False
    if any(
        record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        for record in state.events.subscriptions
    ):
        return False
    # Every unsettled Operation is current state, so a Context whose history
    # is not loaded answers the same.
    return all(
        operation.phase is OperationPhase.SETTLED
        for operation in state.current_operations.operations
    )


def _awaits_a_person(state: ContextState, item: WorkItemRecord) -> bool:
    """Whether an open WorkItem declares it waits for a person's answer.

    A card is always answered by a person. A message is when its Channel has
    a member that is not an Agent: the Dashboard, a chat or a mail address.
    """

    wait = item.waiting_for
    if wait is None or wait.kind is not WorkWaitKind.MESSAGE:
        return False
    message = message_by_id(state.communication, MessageId(wait.target_id))
    if message is None:
        return False
    if isinstance(message.content, InteractionRequestContent):
        return True
    return any(
        member.endpoint.descriptor.kind is not EndpointKind.CONTEXT
        for member in members_for_channel(state.communication, message.channel_id)
    )


__all__ = ["waits_only_for_reply"]
