"""Decide whether a pending Inbox input wakes the model, against current state.

The wake table says which inputs wake; this applies it to one input of a
Context at a scheduling boundary. Every reader asks here.
"""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunSettlement,
    CodeRunStillRunning,
)
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
    RunSkillActivated,
    RunSkillDeactivated,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DELIVERY_SUCCEEDED
from perdura.kernel.execution.step_report_body import STEP_REPORT
from perdura.kernel.inbox.entries import require_inbox_entry
from perdura.kernel.inbox.retained import first_retained_delivery
from perdura.kernel.inbox.wake_table import InboxInputKind, input_wakes
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.delivery_wake import wake_admits
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
    restates_a_settlement,
)
from perdura.kernel.run.final_failure import steps_ended
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import MessageId, RunId

_REOPENS_ENDED_STEPS = frozenset({MESSAGE_POSTED, CONTEXT_METADATA_CHANGED})
_ENDED_EXECUTION_PHASES = frozenset(
    {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
)


def context_input_wakes(
    state: ContextState,
    message_id: MessageId,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    run_id: RunId | None = None,
    readiness_operations: OperationState | None = None,
) -> bool:
    """One current-state decision for park, Step and Context execution admission.

    Arrival records audience and message facts only. Callers ask when deciding
    what runs next, including reconciliation after a Step stops or an idle
    Context receives input. No answer is retained in a delivery.
    """

    entry = require_inbox_entry(state, message_id)
    claimed = entry.input
    if claimed is not None and claimed.claimed:
        # A coroutine, a subscription or the router took it before the model.
        return False
    name = entry.name
    if claimed is not None and name in {DELIVERY_SUCCEEDED, DELIVERY_ABANDONED}:
        return input_wakes(InboxInputKind.DELIVERY_SETTLED)
    if claimed is not None and name in CALL_END_MESSAGE_NAMES:
        # Only a call nobody awaited any more became an input of its own.
        return input_wakes(InboxInputKind.UNAWAITED_RESULT)
    if (
        (claimed is None or name in SOURCE_FAILURE_MESSAGE_NAMES)
        and name not in _REOPENS_ENDED_STEPS
        and steps_ended(state)
    ):
        # A report of the ended Run's own calls, or of a source's health, is
        # read with the next input. A connection that keeps failing would
        # otherwise start a Run for every failure.
        return False
    if name == STEP_REPORT:
        # What a Step reports is for the next Step of its Run. A Run that
        # failed or was cancelled has none, and what replaces it answers the
        # Run's own input.
        delivery = first_retained_delivery(state, message_id)
        if delivery is not None and run_by_id(state, delivery.run_id).phase in (
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        ):
            return False
    if name in (RUN_SKILL_ACTIVATED, RUN_SKILL_DEACTIVATED):
        # A Run's admission activates the Skills it carries on, and that Run
        # reads them in its prompt. Only a change inside a running Step chain
        # is news to it.
        _, change = entry.message(definitions)
        if (
            not isinstance(change.data, RunSkillActivated | RunSkillDeactivated)
            or not run_by_id(state, change.data.run_id).step_ids
        ):
            return False
    if name == CODE_RUN_SETTLED:
        settlement = CodeRunSettlement.model_validate(entry.body)
        if (
            not settlement.wakes
            or settlement.claim.goal_revision != state.code_runs.goal_revision.value
        ):
            return False
    if name == CODE_RUN_STILL_RUNNING:
        # A reminder about a CodeRun that has since settled says nothing new.
        reminder = CodeRunStillRunning.model_validate(entry.body)
        claim = state.code_runs.running_claim(reminder.claim_id)
        if claim is None or claim.goal_revision != state.code_runs.goal_revision.value:
            return False
    if name == CONTEXT_MESSAGE_RECEIVED:
        if claimed is None:
            raise ValueError("A received message requires its conversation input")
        return state.communication.posted_message(
            claimed.source_message_id
        ).sender_endpoint_id != context_endpoint_id(state.record.context_id)
    if (
        name == HANDLE_READY
        and state.record.layer is not AgentRole.PERSONAL
        and entry.schema_version in HANDLE_READY_DECODABLE_VERSIONS
    ):
        # Personal hears every outcome of a workspace it opened: a restated
        # readiness wakes it as the first one did.
        ready = decode_handle_ready(entry.body, schema_version=entry.schema_version)
        operations = (
            state.operations if readiness_operations is None else readiness_operations
        )
        if restates_a_settlement(ready, entry.meta.caused_by, operations) and (
            state.code_runs.active_inference() is None
            and (
                not legacy_runs.retained_runs(state)
                or legacy_runs.retained_runs(state)[-1].phase in _ENDED_EXECUTION_PHASES
            )
        ):
            return False
    if not definitions.has_visibility(name):
        return True
    first = first_retained_delivery(state, message_id)
    addressed_run_id = run_id if first is None else first.run_id
    _, message = entry.message(definitions)
    if (
        isinstance(message.data, MessagePosted)
        and message.data.sender_endpoint_id
        == context_endpoint_id(state.record.context_id)
        and (
            message.data.origin is None
            or (
                addressed_run_id is not None
                and (
                    run_position(state, addressed_run_id) is None
                    or not run_by_id(state, addressed_run_id).step_ids
                )
            )
        )
    ):
        # What this Agent posts outside a Step, from its code or while an
        # inference is in flight, a card included, is no input: the next
        # inference reads it in its tail. A Step's own post names its Run, and
        # the visibility rule below exempts that Run.
        return False
    return wake_admits(
        definitions.resolve_visibility(name).wake,
        message,
        MessageVisibilityContext(
            context_id=state.record.context_id,
            run_id=addressed_run_id,
            committed_state=state,
        ),
    )


__all__ = ["context_input_wakes"]
