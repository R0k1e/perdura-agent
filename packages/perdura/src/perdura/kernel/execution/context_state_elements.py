"""The current-state section: one entry per live fact, from the Context's snapshots.

Each element below reads one kind of current fact and returns its entries;
``CURRENT_STATE_ELEMENTS`` lists them in prompt order, and a new kind of
current fact is one more element there. Entry ids are stable names of the
fact they show (``work:w_…``, ``var:invoices``), so an Agent's hide or rewrite
of an entry, stored as a ``StateOverride``, holds until that fact's own text
changes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import StrEnum, unique

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
)
from perdura.kernel.context.context_sections import (
    ContextEntry,
    StateOverride,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_functions_section,
    render_handles_section,
    render_variables_section,
)
from perdura.kernel.inbox.entries import said_input
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import open_runs
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import MUTATING_RUN_PHASES, SETTLED_RUN_PHASES
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    WorkItemId,
)
from perdura.primitive.text import (
    Keep,
    fold_text,
    next_call,
    omission_comment,
    whole_at,
)
from pydantic import BaseModel, ConfigDict

INBOX_KIND = "inbox"
WORK_ITEM_KIND = "work_item"
RUNNING_CODE_KIND = "running_code"
CARD_KIND = "card"
NEEDS_DECISION_KIND = "needs_decision"
VARIABLE_KIND = "variable"
FUNCTION_KIND = "function"
HANDLE_KIND = "handle"
WORKSPACE_KIND = "workspace"
ROUTED_KIND = "routed"
WORKSPACE_ENTRY_PREFIX = "workspace:"
_WORKSPACE_ABOUT_CHARS = 120
_PROGRESS_CHARS = 160
_WORKING_RUN_PHASES = MUTATING_RUN_PHASES | {RunPhase.QUEUED}
# How many routed messages the routed entry names.
_ROUTED_LATEST = 5
# How many recent settlements are checked for an unanswered NeedsDecision.
_DECISION_LOOKBACK = 32
_PAYLOAD_EXCERPT_CHARS = 1500


def _excerpt_of(text: str, record_id: object) -> str:
    """At most the excerpt budget of one record, with its mark when cut."""

    return fold_text(
        text,
        limit=_PAYLOAD_EXCERPT_CHARS,
        keep=Keep.START,
        where=next_call(f"await me.history(refs=[{str(record_id)!r}])"),
    ).text


# What all variables may hold together, as in render_variables_section.
_VARIABLES_CHAR_LIMIT = 8_000
# The settlement command, named here as code_run_definitions names it.
_SETTLE_CODE_RUN = CommandName("code_run.settle")

StateElement = Callable[["StateReading"], tuple[ContextEntry, ...]]


@unique
class WorkspaceStatus(StrEnum):
    """What one Workspace is doing, as its directory row says it."""

    IDLE = "idle"
    INFERRING = "inferring"
    RUNNING_CODE = "running code"
    WAITING_FOR_USER = "waiting for the user"
    PAUSED = "paused"
    # Its owner cannot serve now; the reading says why.
    UNAVAILABLE = "unavailable"


class DelegatedWork(BaseModel):
    """How far a Workspace is with one WorkItem its delegator gave it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    phase: WorkPhase
    progress: str | None = None


class WorkspaceReading(BaseModel):
    """One open Workspace, as its own snapshot states it, or why it cannot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    name: str | None = None
    instructions: str
    status: WorkspaceStatus
    delegated: tuple[DelegatedWork, ...] = ()
    # The sentence a call to an unavailable Workspace is refused with.
    unavailable_reason: str | None = None


def workspace_reading(state: ContextState) -> WorkspaceReading:
    """Read one Workspace's directory row from its own current state."""

    record = state.record
    return WorkspaceReading(
        context_id=record.context_id,
        name=record.title,
        instructions=record.instructions,
        status=_workspace_status(state),
        delegated=tuple(
            DelegatedWork(
                work_item_id=item.work_item_id,
                phase=item.phase,
                progress=item.progress,
            )
            for item in state.work.items
            if item.delegation is not None
            and item.delegation.delegator_context_id == record.parent_context_id
        ),
    )


def _workspace_status(state: ContextState) -> WorkspaceStatus:
    """The one status shown when several hold: what needs a person goes first."""

    if state.record.paused:
        return WorkspaceStatus.PAUSED
    if unanswered_cards(state):
        return WorkspaceStatus.WAITING_FOR_USER
    if state.code_runs.running:
        return WorkspaceStatus.RUNNING_CODE
    if any(
        run.phase in _WORKING_RUN_PHASES for run in legacy_runs.retained_runs(state)
    ):
        return WorkspaceStatus.INFERRING
    return WorkspaceStatus.IDLE


def unanswered_cards(
    state: ContextState,
) -> tuple[PostedCommunicationMessage, ...]:
    """The cards and questions this Context posted that a person can still answer."""

    # The open requests are indexed, and a current view holds every one.
    return tuple(
        message
        for message in state.communication.open_requests()
        if isinstance(message.content, InteractionRequestContent)
        and message.content.context_id == state.record.context_id
        and approval_still_applies(state, message.content, message.message_id)
    )


class StateReading:
    """What one rendering of current state reads.

    ``workspaces`` is Personal's directory, read from the Workspaces' own
    snapshots: the one kind of current fact this Context's state cannot hold.
    ``namespace`` is the observed namespace with its Handles as they are now;
    without it the Handles read as their code last observed them.
    """

    def __init__(
        self,
        state: ContextState,
        *,
        now: OccurredAt | None = None,
        current_run: RunId | None = None,
        current_inference: OperationId | None = None,
        workspaces: tuple[WorkspaceReading, ...] = (),
        namespace: AgentDataPlaneNamespaceObservation | None = None,
    ) -> None:
        self.state = state
        self.now = now
        self.current_run = current_run
        self.current_inference = current_inference
        self.workspaces = workspaces
        self.namespace = namespace


def _entry(
    entry_id: str, kind: str, text: str, sources: tuple[str, ...] = ()
) -> ContextEntry:
    return ContextEntry(id=entry_id, kind=kind, text=text, sources=sources)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def inbox_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Inputs waiting for a later inference, each once."""

    state = reading.state
    entries: list[ContextEntry] = []
    seen: set[str] = set()
    for run in open_runs(state):
        if (
            run.phase is not RunPhase.QUEUED
            or run.invocation.run_id == reading.current_run
        ):
            continue
        invocation = run.invocation
        origin = invocation.communication_origin
        input_id = (
            origin.message_id if origin is not None else invocation.wake_message_id
        )
        if input_id is None or str(input_id) in seen:
            continue
        seen.add(str(input_id))
        said = said_input(state, input_id)
        if said is not None:
            body = json.dumps(said.body, ensure_ascii=False, default=str)
            text = f"{said.name} {input_id}: {_excerpt_of(body, input_id)}"
        else:
            text = f"message {input_id}, waiting for the next inference"
        entries.append(_entry(f"inbox:{input_id}", INBOX_KIND, text, (str(input_id),)))
    # A waiting input is unclaimed, and so live.
    for item in state.inbox.entries:
        if not item.unowned or str(item.message_id) in seen:
            continue
        said = said_input(state, item.message_id)
        if said is None:
            continue
        body = json.dumps(said.body, ensure_ascii=False, default=str)
        text = f"{said.name} {item.message_id}: {_excerpt_of(body, item.message_id)}"
        entries.append(
            _entry(
                f"inbox:{item.message_id}", INBOX_KIND, text, (str(item.message_id),)
            )
        )
    return tuple(entries)


def needs_decision_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Every NeedsDecision settlement whose input no inference has taken yet."""

    state = reading.state
    entries: list[ContextEntry] = []
    for settlement in state.code_runs.settled[-_DECISION_LOOKBACK:]:
        if settlement.outcome is not CodeRunOutcome.NEEDS_DECISION:
            continue
        frame_id = derive_message_id(
            derive_downstream_command_id(settlement.claim.claim_id, _SETTLE_CODE_RUN), 0
        )
        # One taken has a consumer, and a settled one was taken.
        entry = state.inbox.live(frame_id)
        if entry is None or entry.claimed:
            continue
        if entry.name != CODE_RUN_SETTLED:
            continue
        reason = "" if settlement.decision is None else settlement.decision.reason
        code_run = str(settlement.claim.code_run_id)
        entries.append(
            _entry(
                f"decision:{code_run}",
                NEEDS_DECISION_KIND,
                f"{code_run} needs a decision: {reason}",
                (code_run,),
            )
        )
    return tuple(entries)


def work_item_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """The Context's own open WorkItems."""

    state = reading.state
    entries = []
    for item in state.work.open_items(state.record.context_id):
        text = f"{item.work_item_id} [{item.phase.value}] {item.goal}"
        if item.done_when:
            text += f"\n  done when: {'; '.join(item.done_when)}"
        if item.delegation is not None:
            delegator = item.delegation.delegator_context_id
            text += (
                f"\n  delegated by {'the person' if delegator is None else delegator}"
            )
            if item.delegation.returns is not None:
                text += f"\n  returns: {_json(item.delegation.returns)}"
            if item.delegation.inputs is not None:
                text += f"\n  inputs: {_json(item.delegation.inputs)}"
        if item.progress is not None:
            text += f"\n  progress: {item.progress}"
        if item.waiting_for is not None:
            text += f"\n  waiting for: {item.waiting_for.model_dump_json()}"
        entries.append(
            _entry(
                f"work:{item.work_item_id}",
                WORK_ITEM_KIND,
                text,
                (str(item.work_item_id),),
            )
        )
    return tuple(entries)


def running_code_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Each running CodeRun: its title, running time and the names it writes."""

    queue = reading.state.code_runs
    entries = []
    for claim in queue.running:
        submission = queue.submission(claim.code_run_id)
        text = str(claim.code_run_id)
        if submission is not None:
            if submission.title is not None:
                text += f" {json.dumps(submission.title, ensure_ascii=False)}"
            if reading.now is not None and submission.submitted_at is not None:
                elapsed = max(
                    0, int(float(reading.now) - float(submission.submitted_at))
                )
                # Whole minutes keep the entry's text, and so a hide, stable
                # between inferences close together.
                text += f"  running {elapsed // 60} min"
            if submission.write_names:
                text += f"  writes {', '.join(submission.write_names)}"
        entries.append(
            _entry(
                f"running:{claim.code_run_id}",
                RUNNING_CODE_KIND,
                text,
                (str(claim.code_run_id),),
            )
        )
    return tuple(entries)


def card_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Cards and questions this Agent posted that nobody answered yet."""

    entries = []
    for message in unanswered_cards(reading.state):
        content = message.content
        if not isinstance(content, InteractionRequestContent):
            continue
        request = _excerpt_of(
            json.dumps(content.request.model_dump(mode="json"), ensure_ascii=False),
            message.message_id,
        )
        entries.append(
            _entry(
                f"card:{message.message_id}",
                CARD_KIND,
                f"{message.message_id} unanswered: {request}",
                (str(message.message_id),),
            )
        )
    return tuple(entries)


def namespace_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """One entry per function, Handle and variable of the shared namespace."""

    state = reading.state
    view = state.code_runs.namespace_view
    head = state.namespace_head
    if view is None or head is None or head.code_run_claim_id != view.claim_id:
        return ()
    observation = view.observed() if reading.namespace is None else reading.namespace
    queue = state.code_runs
    writing: dict[str, list[str]] = {}
    for claim in queue.running:
        submission = queue.submission(claim.code_run_id)
        if submission is not None:
            for name in submission.write_names:
                writing.setdefault(name, []).append(str(claim.code_run_id))

    def annotate(public_path: str, writer_id: str | None) -> str:
        notes: list[str] = []
        writer = view.writer(writer_id)
        if writer is not None:
            notes.append(
                f"written by {writer.code_run_id}"
                + ("" if writer.title is None else f" ({writer.title})")
            )
        running = writing.get(public_path)
        if running:
            notes.append(f"being written by {', '.join(running)}")
        return f"  # {'; '.join(notes)}" if notes else ""

    entries: list[ContextEntry] = []
    for function in observation.functions:
        entries.append(
            _entry(
                f"fn:{function.public_path}",
                FUNCTION_KIND,
                render_functions_section((function,), annotate=annotate),
            )
        )
    for handle in observation.handles:
        text = render_handles_section(
            (handle,),
            flat_handle_container_public_paths=(
                observation.flat_handle_container_public_paths
            ),
        )
        if text:
            entries.append(_entry(f"handle:{handle.public_path}", HANDLE_KIND, text))
    used = 0
    for index, variable in enumerate(observation.variables):
        single = AgentDataPlaneNamespaceObservation.model_validate(
            {
                **observation.model_dump(mode="python"),
                "variables": (variable,),
                "functions": (),
                "handles": (),
            }
        )
        text = render_variables_section(single, annotate=annotate)
        if not text:
            continue
        used += len(text)
        if used > _VARIABLES_CHAR_LIMIT:
            rest = observation.variables[index:]
            entries.append(
                _entry(
                    "variables:omitted",
                    VARIABLE_KIND,
                    omission_comment(len(rest), "variables", whole_at("their names")),
                )
            )
            break
        entries.append(_entry(f"var:{variable.public_path}", VARIABLE_KIND, text))
    return tuple(entries)


def _one_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def workspace_entry_id(context_id: ContextId) -> str:
    return f"{WORKSPACE_ENTRY_PREFIX}{context_id}"


def workspace_directory_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Each open Workspace of Personal: its name, what it does, what it is for,
    and one line per delegation in progress there.

    Personal's own delegation record says which delegations are open; how far
    each one is comes from the WorkItem in the Workspace's snapshot.
    """

    open_delegations: dict[ContextId, list[WorkItemId]] = {}
    for record in reading.state.delegations:
        if record.outcome is None:
            open_delegations.setdefault(record.receiver_context_id, []).append(
                record.work_item_id
            )
    entries = []
    for workspace in reading.workspaces:
        text = str(workspace.context_id)
        if workspace.name is not None:
            text += f"  {_json(workspace.name)}"
        about = _one_line(workspace.instructions, _WORKSPACE_ABOUT_CHARS)
        text += f"  {workspace.status.value}  {_json(about)}"
        if workspace.unavailable_reason is not None:
            text += f"\n  {workspace.unavailable_reason}"
        received = {item.work_item_id: item for item in workspace.delegated}
        for work_item_id in open_delegations.get(workspace.context_id, ()):
            item = received.get(work_item_id)
            text += f"\n  delegated {work_item_id}"
            if item is None:
                text += " [not received yet]"
                continue
            text += f" [{item.phase.value}]"
            if item.progress is not None:
                text += f" {_one_line(item.progress, _PROGRESS_CHARS)}"
        entries.append(
            _entry(
                workspace_entry_id(workspace.context_id),
                WORKSPACE_KIND,
                text,
                (str(workspace.context_id),),
            )
        )
    return tuple(entries)


def routed_since_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Messages routed or claimed without waking this Agent since it last ran."""

    state = reading.state
    previous = next(
        (
            run.transitioned_at
            for run in reversed(legacy_runs.retained_runs(state))
            if run.invocation.run_id != reading.current_run
            and run.phase in SETTLED_RUN_PHASES
            and not is_idle_maintenance(run.invocation)
        ),
        None,
    )
    native_previous = next(
        (
            admission.lifecycle.settled_at
            for admission in reversed(state.code_runs.admissions)
            if admission.origin.operation_id != reading.current_inference
            and not admission.maintenance
            and admission.lifecycle is not None
            and admission.lifecycle.settled_at is not None
        ),
        None,
    )
    if native_previous is not None and (previous is None or native_previous > previous):
        previous = native_previous
    routed = []
    # One routed or claimed before the last turn ended has settled.
    for item in state.inbox.entries:
        if item.claimed_by is None or item.claimed_by.kind in {
            InputClaimKind.CODE,
            InputClaimKind.INFERENCE,
            InputClaimKind.RUN,
        }:
            continue
        posted = message_by_id(state.communication, item.source_message_id)
        if posted is None or (
            previous is not None and float(posted.occurred_at) <= float(previous)
        ):
            continue
        routed.append((item.claimed_by, posted))
    if not routed:
        return ()
    counts: dict[tuple[str, str], int] = {}
    for claim, _ in routed:
        key = (claim.kind.value, claim.consumer_id)
        counts[key] = counts.get(key, 0) + 1
    rows = [f"{kind} {consumer}: {count}" for (kind, consumer), count in counts.items()]
    latest = routed[-_ROUTED_LATEST:]
    # The messages themselves are in the tail; this says who took them.
    rows.extend(
        f"  {posted.message_id} -> {claim.consumer_id}" for claim, posted in latest
    )
    return (
        _entry(
            "routed",
            ROUTED_KIND,
            "Routed since your last inference:\n" + "\n".join(rows),
            tuple(str(posted.message_id) for _, posted in latest),
        ),
    )


# The current-state elements in prompt order. Another kind of current fact
# adds its element here.
CURRENT_STATE_ELEMENTS: tuple[StateElement, ...] = (
    inbox_entries,
    needs_decision_entries,
    work_item_entries,
    running_code_entries,
    card_entries,
    namespace_entries,
    workspace_directory_entries,
    routed_since_entries,
)


def current_state_entries(
    reading: StateReading,
) -> tuple[ContextEntry, ...]:
    """Every current-state entry as the Runtime renders it, before overrides."""

    return tuple(
        entry for element in CURRENT_STATE_ELEMENTS for entry in element(reading)
    )


def overridden(
    entries: tuple[ContextEntry, ...], overrides: tuple[StateOverride, ...]
) -> tuple[ContextEntry, ...]:
    """Apply the Agent's hides and rewrites that still match their fact."""

    by_id = {item.id: item for item in overrides}
    shown: list[ContextEntry] = []
    for entry in entries:
        override = by_id.get(entry.id)
        if override is None or override.digest != entry.digest():
            shown.append(entry)
        elif override.text is not None:
            shown.append(entry.model_copy(update={"text": override.text}))
    return tuple(shown)


__all__ = [
    "CARD_KIND",
    "CURRENT_STATE_ELEMENTS",
    "FUNCTION_KIND",
    "HANDLE_KIND",
    "INBOX_KIND",
    "NEEDS_DECISION_KIND",
    "ROUTED_KIND",
    "RUNNING_CODE_KIND",
    "VARIABLE_KIND",
    "WORKSPACE_ENTRY_PREFIX",
    "WORKSPACE_KIND",
    "WORK_ITEM_KIND",
    "StateElement",
    "StateReading",
    "WorkspaceReading",
    "WorkspaceStatus",
    "current_state_entries",
    "overridden",
    "workspace_reading",
]
