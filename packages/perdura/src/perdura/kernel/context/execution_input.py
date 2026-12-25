"""Which pending Context inputs are still to admit their execution."""

from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.inputs import read_by_retained_run
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wakes import context_input_wakes
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)


def holds_input_to_judge(state: ContextState) -> bool:
    """Whether the state holds input whose wake is still to be decided.

    Deciding it can read history, such as which results the Agent's code
    already read. A Context holding none decides from current state.
    """

    return any(item.unowned for item in state.inbox.entries)


def pending_context_event_origins(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[InboxEntry, ...]:
    """Event inputs still waiting to admit their one receiving execution."""
    triggered = {
        run.invocation.wake_message_id for run in legacy_runs.retained_runs(state)
    }
    # An unclaimed input is live.
    return tuple(
        item
        for item in state.inbox.entries
        if item.channel_id is None
        and item.unowned
        and item.message_id not in triggered
        and context_input_wakes(state, item.message_id, definitions)
    )


def holds_waking_input(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether an input nobody consumed yet will admit an execution."""

    # An input that can still wake has no consumer, or a Run recorded before
    # native execution has it, so it is live.
    if pending_context_event_origins(state, definitions):
        return True
    runs = legacy_runs.retained_runs(state)
    triggered = {run.invocation.wake_message_id for run in runs} | {
        run.invocation.communication_origin.message_id
        for run in runs
        if run.invocation.communication_origin is not None
    }
    triggered.update(
        item.origin.input_message_id for item in state.code_runs.admissions
    )
    triggered.update(
        item.communication_origin.message_id
        for item in state.code_runs.admissions
        if item.communication_origin is not None
    )
    return any(
        item.message_id not in triggered
        and not read_by_retained_run(state, item.message_id)
        and context_input_wakes(state, item.message_id, definitions)
        for item in state.inbox.entries
    )
