"""State-determined next calls for the work result surface and waits."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MailboxItemKind,
    mailbox_item_kind,
    viewer_open_work_items,
)
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.documentation_snapshot import (
    render_next_calls_guide,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    resolve_message_source_authority,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.state import _WORK_TRANSITIONS

# GUIDE-CANDIDATES-001 source: the concrete WorkItemHandle method(s) that
# invoke each closed FSM trigger name `_WORK_TRANSITIONS` (kernel/job/work/
# state.py) declares. `wait` maps to three methods because
# WorkItemHandle exposes three distinct ways to register a wait
# (kernel_operation="work.register_wait" on each); every other trigger maps
# to exactly one method whose own `kernel_ops` names the matching
# `work.<trigger>` operation (`plugins/builtin/task/tools/work_handle.py`).
# This is a derivation aid, not a second transition table: the trigger
# vocabulary and its legality per phase still come from `_WORK_TRANSITIONS`
# alone.
_TRIGGER_HANDLE_METHODS: dict[str, tuple[str, ...]] = {
    "start": ("WorkItemHandle.start",),
    "wait": ("WorkItemHandle.wait",),
    "withdraw": ("WorkItemHandle.withdraw",),
    "complete": ("WorkItemHandle.complete",),
    "cancel": ("WorkItemHandle.cancel",),
}


def legal_trigger_targets(phase: WorkPhase) -> tuple[str, ...]:
    """Every Handle-method target `_WORK_TRANSITIONS` allows from `phase`."""

    targets: list[str] = []
    for transition in _WORK_TRANSITIONS:
        if transition["source"] is not phase:
            continue
        targets.extend(_TRIGGER_HANDLE_METHODS.get(transition["trigger"], ()))
    # Waiting is an independent subscription while the Work commitment stays
    # ACTIVE; it is intentionally not a phase transition in `_WORK_TRANSITIONS`.
    if phase is WorkPhase.ACTIVE:
        targets.extend(_TRIGGER_HANDLE_METHODS["wait"])
    return tuple(targets)


def trigger_targets(trigger: str) -> tuple[str, ...]:
    """The Handle-method targets one `_WORK_TRANSITIONS` trigger name reaches.

    The mapping stays private; a caller that needs to name one trigger's
    methods -- to include or to exclude them -- asks here rather than
    transcribing them, which is the same reason `legal_trigger_targets` exists.
    """

    return _TRIGGER_HANDLE_METHODS.get(trigger, ())


def state_permitted_targets(phase: WorkPhase) -> tuple[str, ...]:
    return legal_trigger_targets(phase)


def _resolve_work_item_goal(
    context: AgentViewContext,
    work_item_id: object,
) -> str | None:
    """The goal `[Handles]` shows for `work_item_id`, when the context binds one.

    MBX-004/MBX-009: a guide names a WorkItem by goal, never by
    `work_item_id` -- `[Handles]` carries no such identifier. Returns `None`
    when `work_item_id` is missing, not a string, or names no binding this
    context carries, so a caller renders with no receiver clause rather than
    fabricate one.
    """

    if not isinstance(work_item_id, str) or not work_item_id:
        return None
    return next(
        (
            binding.goal
            for binding in context.work_item_goals
            if binding.work_item_id == work_item_id
        ),
        None,
    )


WORK_TOOL_RESULT = parse_message_name("plugin.tool-work.tool_result")


def work_tool_result_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Render the WorkItem transition(s) the current result selects (N-ary).

    Bound to `plugin.tool-work.tool_result`, the calling Task's own mailbox
    item for one Work tool outcome.
    """

    if message.meta.name != WORK_TOOL_RESULT:
        return ()
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=PluginToolResultPayload,
        location="task.work_tool_guide.message.data",
    )
    return work_tool_result_payload_guide(payload, context)


def work_tool_result_payload_guide(
    payload: PluginToolResultPayload,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The same rendering, over the payload rather than over the Message.

    The Work refusal codes it dispatches on are what scope it to the Work
    surface; the Message name never contributed to the answer.
    """

    if context.tool_docs_snapshot is None:
        return ()
    if payload.error is not None and payload.error.code == "work_transition_invalid":
        # MBX-009: the candidates are the transition's own `allowed_triggers`
        # -- the FSM refusal's admitted-trigger set (`next_phase`, state.py)
        # or a Work decision's own richer refusal (decisions.py,
        # wait_decisions.py) -- never a phase table read independently here.
        details = payload.error.details
        if isinstance(details, Mapping):
            allowed = details.get("allowed_triggers")
            phase_name = details.get("phase")
            current = details.get("trigger")
            if (
                isinstance(allowed, list)
                and allowed
                and isinstance(phase_name, str)
                and isinstance(current, str)
            ):
                allowed_triggers: list[str] = [
                    trigger for trigger in allowed if isinstance(trigger, str)
                ]
                targets: list[str] = []
                for trigger in allowed_triggers:
                    targets.extend(_TRIGGER_HANDLE_METHODS.get(trigger, ()))
                if targets:
                    reason = (
                        f"phase={phase_name!r} rejects {current!r}; the only "
                        f"legal transition is {allowed_triggers[0]}."
                        if len(allowed_triggers) == 1
                        else (
                            f"phase={phase_name!r} rejects {current!r}; legal "
                            "transitions from this phase are "
                            f"{sorted(set(allowed_triggers))!r}."
                        )
                    )
                    # `work_item_id` is not yet threaded onto this refusal's
                    # published `details` (state.py's WorkTransitionError
                    # carries no such field, and recorded_syscall_dispatcher.py's
                    # `_normalize_vfs_error` -- neither file owned by this
                    # change -- would need to add it); read defensively so a
                    # future addition is picked up with no further change
                    # here, and omit the receiver clause until then.
                    receiver = _resolve_work_item_goal(
                        context, details.get("work_item_id")
                    )
                    guides = render_next_calls_guide(
                        context.tool_docs_snapshot,
                        reason,
                        tuple(targets),
                        receiver=receiver,
                    )
                    if guides:
                        return guides
    if payload.error is not None and payload.error.code == "work_wait_refused":
        # The transition itself was legal from this phase -- what failed is the
        # operation's own precondition, so `allowed_triggers` says nothing and
        # there is no held-wait state to read either (this refusal fires from
        # the operation's own precondition, not from a Work transition). The
        # phase is the only signal available: a READY or terminal item has no
        # wait-related call to offer, so this stays silent for those and only
        # ever renders for ACTIVE, using `legal_trigger_targets` -- the one
        # genuine case MBX-009 keeps a phase-table read for.
        details = payload.error.details
        phase_name = details.get("phase") if isinstance(details, Mapping) else None
        if isinstance(phase_name, str):
            phase = next(
                (value for value in WorkPhase if value.value == phase_name), None
            )
            if phase is WorkPhase.ACTIVE:
                guides = render_next_calls_guide(
                    context.tool_docs_snapshot,
                    "This wait was refused; the WorkItem remains active.",
                    legal_trigger_targets(phase),
                )
                if guides:
                    return guides
    return ()


def requester_instruction_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Name the open WorkItems a new message from the Requester lands on.

    Fires on a posted Message with USER authority while the viewing Task holds
    open WorkItems. It lists their goals and the reconciliation the base
    instruction asks for; what to keep, change or drop is the Agent's to
    decide. A message from the viewing Task's parent Task is ``agent`` data,
    not an instruction, so it owes no reconciliation: a child Task's
    instruction from its parent is its task description.

    MBX-015 (G5): skips a message whose content answers this Task's own
    outstanding interaction request (INV-4, WK-51) rather than treating it as
    a new instruction to reconcile -- an ``InteractionResponseContent`` is an
    answer to something this Task itself asked, never a spontaneous change of
    plan from the Requester. The communication contributor (kernel/
    communication, out of this file's scope) names the waiting WorkItem's own
    read call for that case instead.
    """

    source = message.meta.source
    if mailbox_item_kind(message.meta.name) is MailboxItemKind.RECORD or not isinstance(
        source, EndpointMessageSource
    ):
        return ()
    if isinstance(message.data, MessagePosted) and isinstance(
        message.data.content, InteractionResponseContent
    ):
        return ()
    from_user = (
        resolve_message_source_authority(source, context.endpoint_authorities)
        is MessageAuthority.USER
    )
    open_items = viewer_open_work_items(context)
    if not from_user or not open_items:
        return ()
    goals = "; ".join(binding.goal for binding in open_items)
    return (
        "This message from your Requester arrives while these WorkItems are "
        f"open: {goals}. Its instructions take precedence where they change the goal. Reconcile it with the open work: update what "
        "it changes, cancel what it makes obsolete, and tell the Requester what "
        "you kept, changed, and dropped.",
    )


def work_wait_resolved_guides(context: AgentViewContext) -> tuple[str, ...]:
    """A resolved wait needs no repeated standard-path instructions."""

    del context
    return ()


def work_wait_deadline_noticed_guides(context: AgentViewContext) -> tuple[str, ...]:
    """State the exceptional deadline case and every remaining option."""

    del context
    return (
        "This wait's deadline passed before it matched. The wait is still "
        "registered and may match later; the deadline proves only that time "
        "elapsed. You can keep it, replace it with item.wait(...), withdraw it "
        "with item.withdraw(), or cancel the WorkItem. Withdraw before complete().",
    )


__all__ = [
    "WORK_TOOL_RESULT",
    "legal_trigger_targets",
    "state_permitted_targets",
    "trigger_targets",
    "work_tool_result_guide",
    "work_tool_result_payload_guide",
    "work_wait_deadline_noticed_guides",
    "work_wait_resolved_guides",
]
