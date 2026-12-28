"""The current-state section: one entry per live fact, read from the Context's rows.

Each element below reads one kind of current fact and returns its entries;
The snapshot and the waiting notices each have their own prompt order. Entry ids are stable names of the
fact they show (``work:w_…``, ``var:invoices``), so an Agent's hide or rewrite
of an entry, stored as a ``StateOverride``, holds until that fact's own text
changes.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import StrEnum, unique

from perdura.abi.context_observation import (
    subscription_line,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.events import (
    FileEventSource,
    RuntimeEventSourceSpec,
    SubscriptionHoldReason,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.communication.card_queries import approval_still_applies
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
)
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ReaderEntry,
    StateOverride,
)
from perdura.kernel.context.entry_text import entry_showing, read_whole
from perdura.kernel.context.events.subscription_reads import (
    LIVE_SUBSCRIPTIONS,
    PAUSED_SUBSCRIPTIONS,
    stopped_by_damage,
)
from perdura.kernel.context.flag_rows import refusing_damage, waits_for_new_work
from perdura.kernel.context.lost_inferences import (
    code_runs_of,
    damaged_inferences,
    how_code_ended,
)
from perdura.kernel.context.observation_rows import agent_subscriptions
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    DELEGATION,
    INPUT,
    MESSAGE,
    NAMESPACE,
    NAMESPACE_VIEW,
    WORK_ITEM,
    active_inference,
    context_of,
    latest,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    handle_container_tallies,
    render_functions_section,
    render_handles_section,
    render_variables_section,
)
from perdura.kernel.execution.workdir_listing import WorkdirListing
from perdura.kernel.inbox.damaged_inputs import (
    channel_of_lost_input,
    is_message_of_this_context,
    lost_inputs,
    sound_inputs,
)
from perdura.kernel.inbox.said_rows import InputReader, what_input_says
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    WorkItemId,
)
from perdura.primitive.text import (
    Keep,
    clip_cell,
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
SUBSCRIPTION_KIND = "subscription"
NEEDS_DECISION_KIND = "needs_decision"
VARIABLE_KIND = "variable"
FUNCTION_KIND = "function"
HANDLE_KIND = "handle"
WORKSPACE_KIND = "workspace"
SUBSCRIPTION_KIND = "subscription"
WORKSPACE_FILES_KIND = "workspace_files"
ROUTED_KIND = "routed"
WORKSPACE_ENTRY_PREFIX = "workspace:"
_WORKSPACE_ABOUT_CHARS = 120
_PROGRESS_CHARS = 160
# How many routed messages the routed entry names.
_ROUTED_LATEST = 5
_PAYLOAD_EXCERPT_CHARS = 1500
# The most one fact of the current state takes in a snapshot or update.
STATE_ENTRY_CHARS = 32_000


def excerpt_of(
    text: str, record_id: object, *, limit: int = _PAYLOAD_EXCERPT_CHARS
) -> str:
    """At most the excerpt budget of one record, with its mark when cut."""

    return fold_text(
        text, limit=limit, keep=Keep.START, where=read_whole(record_id)
    ).text


# How many CodeRuns of one lost Inference are named; me.history() has the rest.
_LOST_CODE_LIMIT = 12
# What all variables may hold together, as in render_variables_section.
_VARIABLES_CHAR_LIMIT = 8_000
# Bounds for [Current state] subscription entries; events.list_subscriptions() has the rest.
_SUBSCRIPTION_LIMIT = 24
_SUBSCRIPTION_LINE_CHARS = 320
_SUBSCRIPTIONS_CHAR_LIMIT = 4_000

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


def workspace_reading(rows: RowReader) -> WorkspaceReading:
    """Read one Workspace's directory row from its own rows."""

    context = context_of(rows)
    return WorkspaceReading(
        context_id=context.context_id,
        name=context.title,
        instructions=context.instructions,
        status=_workspace_status(rows),
        delegated=tuple(
            DelegatedWork(
                work_item_id=item.work_item_id,
                phase=item.phase,
                progress=item.progress,
            )
            for item in rows.all(WORK_ITEM)
            if item.delegation is not None
            and item.delegation.delegator_context_id == context.parent_context_id
        ),
    )


def _workspace_status(rows: RowReader) -> WorkspaceStatus:
    """The one status shown when several hold: what needs a person goes first."""

    if context_of(rows).paused:
        return WorkspaceStatus.PAUSED
    if unanswered_cards(rows):
        return WorkspaceStatus.WAITING_FOR_USER
    if rows.page(CODE_RUN_CLAIM, RowPage(limit=1)):
        return WorkspaceStatus.RUNNING_CODE
    if active_inference(rows) is not None:
        return WorkspaceStatus.INFERRING
    return WorkspaceStatus.IDLE


def unanswered_cards(rows: RowReader) -> tuple[PostedCommunicationMessage, ...]:
    """The cards and questions this Context posted that a person can still answer."""

    context = context_of(rows)
    return tuple(
        message
        for message in rows.where(MESSAGE, "request", "1")
        if isinstance(message.content, InteractionRequestContent)
        and message.content.context_id == context.context_id
        and response_to(rows, message.message_id) is None
        and approval_still_applies(rows, context, message.content, message.message_id)
    )


class StateReading:
    """What one rendering of current state reads.

    ``workspaces`` is Personal's directory, read from the Workspaces' own
    rows: the one kind of current fact this Context's own rows cannot hold.
    ``namespace`` is the observed namespace with its Handles as they are now;
    without it the Handles read as their code last observed them.
    """

    def __init__(
        self,
        rows: RowReader,
        *,
        workspaces: tuple[WorkspaceReading, ...] = (),
        namespace: AgentDataPlaneNamespaceObservation | None = None,
        initial_workspace: WorkdirListing | None = None,
        timezone_name: str | None = None,
    ) -> None:
        self.named_messages: set[MessageId] = set()
        self.rows = rows
        self.workspaces = workspaces
        self.namespace = namespace
        self.initial_workspace = initial_workspace
        self.timezone_name = timezone_name

    @property
    def reader(self) -> InputReader:
        """The Agent this state is written for."""

        return InputReader(
            self.timezone_name,
            None if self.namespace is None else self.namespace.handles,
        )


def _entry(
    entry_id: str,
    kind: str,
    text: str | tuple[str, ...],
    sources: tuple[str, ...] = (),
    *,
    plain: str | None = None,
) -> ContextEntry:
    """One fact of the current state; a long part of its text is shortened.

    `plain` is the text for no reader in particular, where the reader decides
    some of it.
    """

    parts = (text,) if isinstance(text, str) else text
    entry = entry_showing(
        entry_id, kind, *parts, sources=sources, limit=STATE_ENTRY_CHARS
    )
    if plain is None or plain == text:
        return entry
    return ReaderEntry(
        **dict(entry), plain_digest=_entry(entry_id, kind, plain, sources).digest()
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def inbox_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Inputs waiting for a later inference, each once."""

    entries: list[ContextEntry] = []
    for item in sound_inputs(reading.rows, "unclaimed"):
        said = what_input_says(reading.rows, item, reading.reader)
        stops = ""
        if (damage := refusing_damage(reading.rows, item)) is not None:
            stops = (
                f"\n  starts no work: {damage.kind} {damage.key} cannot be read, "
                "its stored row is damaged, so the permissions of this input are "
                "unknown; "
                + (
                    "it goes on after the next message to this Agent"
                    if waits_for_new_work(reading.rows, item)
                    else "tell whoever waits for it"
                )
            )
        text, plain = (
            f"{said.name} {item.message_id}: "
            + excerpt_of(
                json.dumps(body, ensure_ascii=False, default=str), item.message_id
            )
            + stops
            for body in (said.body, said.fact)
        )
        entries.append(
            _entry(
                f"inbox:{item.message_id}",
                INBOX_KIND,
                text,
                (str(item.message_id),),
                plain=plain,
            )
        )
    for damage in lost_inputs(reading.rows):
        own = is_message_of_this_context(reading.rows, damage)
        what = "message" if own else "input"
        channel_id = channel_of_lost_input(reading.rows, damage)
        where = "" if channel_id is None else f" of channel {channel_id}"
        told = _how_to_tell_the_author(reading.rows.sound_row(MESSAGE, damage.key))
        entries.append(
            _entry(
                f"inbox:unreadable:{damage.key}",
                INBOX_KIND,
                f"{what} {damage.key}{where} cannot be read: its stored row is "
                f"damaged, so it starts no work; {told}",
            )
        )
    return tuple(entries)


def _how_to_tell_the_author(lost: PostedCommunicationMessage | None) -> str:
    """What to do about a Message that starts no work, None when it is lost too."""

    author = None if lost is None else lost.unreached_author
    if lost is None or (author is not None and author.way is None):
        return "tell whoever waits for it"
    way = (
        f"with me.get({str(lost.message_id)!r}).reply(text)"
        if author is None
        else f"{author.way}; me.history(refs=[{str(lost.message_id)!r}]) shows it"
    )
    return "whoever wrote it there may not know: answer them if they should, " + way


def lost_work_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Earlier Inferences whose rows do not read, with how their code ended."""

    entries: list[ContextEntry] = []
    for damage in damaged_inferences(reading.rows):
        code = tuple(
            f"{code_run_id} ({how_code_ended(reading.rows, code_run_id)})"
            for code_run_id in code_runs_of(reading.rows, damage.key)
        )
        shown = code[-_LOST_CODE_LIMIT:]
        text = [
            f"an earlier inference {damage.key} was lost: its stored row is damaged. "
            "What it took and did not answer comes again. Load again each skill you "
            "still need."
        ]
        if code:
            omitted = len(code) - len(shown)
            text.append(
                "\n  its code, whose effects stand: "
                + (f"{omitted} earlier, " if omitted else "")
                + ", ".join(shown)
                + "\n  look at what it did before you repeat any of it"
            )
        else:
            text.append("\n  it ran no code")
        entries.append(
            _entry(f"inference:unreadable:{damage.key}", INBOX_KIND, tuple(text))
        )
    return tuple(entries)


def needs_decision_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Every NeedsDecision settlement whose input no inference has taken yet."""

    entries: list[ContextEntry] = []
    for item in sound_inputs(reading.rows, "unclaimed"):
        if item.name != CODE_RUN_SETTLED:
            continue
        settlement = settlement_of(reading.rows, item.body)
        if settlement.outcome is not CodeRunOutcome.NEEDS_DECISION:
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

    own = context_of(reading.rows).context_id
    entries = []
    for item in reading.rows.where(WORK_ITEM, *WORK_ITEM.unfinished):
        if item.context_id != own:
            continue
        goal = item.goal
        if (
            item.delegation is not None
            and item.delegation.request_message_id in reading.named_messages
        ):
            goal = str(item.delegation.request_message_id)
        text = [f"{item.work_item_id} [{item.phase.value}] ", goal]
        if item.done_when:
            text += ["\n  done when: ", "; ".join(item.done_when)]
        if item.delegation is not None:
            delegator = item.delegation.delegator_context_id
            text.append(
                f"\n  delegated by {'the person' if delegator is None else delegator}"
            )
            if item.delegation.returns is not None:
                text += ["\n  returns: ", _json(item.delegation.returns)]
            if item.delegation.inputs is not None:
                text += ["\n  inputs: ", _json(item.delegation.inputs)]
        if item.progress is not None:
            text += ["\n  progress: ", item.progress]
        if item.waiting_for is not None:
            text += ["\n  waiting for: ", item.waiting_for.model_dump_json()]
        entries.append(
            _entry(
                f"work:{item.work_item_id}",
                WORK_ITEM_KIND,
                tuple(text),
                (str(item.work_item_id),),
            )
        )
    return tuple(entries)


def running_code_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Each running CodeRun: its title, start time and the names it writes."""

    rows = reading.rows
    entries = []
    for claim in rows.all(CODE_RUN_CLAIM):
        submission = rows.get(CODE_RUN, str(claim.code_run_id))
        text = str(claim.code_run_id)
        if submission is not None:
            if submission.title is not None:
                text += f" {json.dumps(submission.title, ensure_ascii=False)}"
            if submission.submitted_at is not None:
                text += f"  started {render_iso_timestamp(float(submission.submitted_at), timezone_name=None)}"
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
    for message in unanswered_cards(reading.rows):
        content = message.content
        if not isinstance(content, InteractionRequestContent):
            continue
        request = excerpt_of(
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


def _pause_status_text(reason: SubscriptionHoldReason | None) -> str:
    """Plain reason a subscription is held and how the Agent resumes it."""

    if reason is SubscriptionHoldReason.CONSECUTIVE_FAILURES:
        cause = "paused: consecutive failures"
    elif reason is SubscriptionHoldReason.OUTCOME_UNKNOWN:
        cause = "paused: unknown outcome"
    elif reason is SubscriptionHoldReason.RECORD_UNREADABLE:
        cause = "paused: a stored record it needs is damaged, repair it first"
    elif reason is not None:
        cause = f"paused: {reason.value}"
    else:
        cause = "paused"
    return f"{cause}; resume with subscription.resume()"


def _watched_folder(source: RuntimeEventSourceSpec) -> str:
    """The folder a file watch looks in, as the Agent's code names it."""

    if not isinstance(source, FileEventSource):
        return ""
    if source.directory is not None:
        return repr(source.directory)
    return (
        "me.workspace"
        if source.root is DataPlaneContentRoot.RUN_WORKDIR
        else "me.agentdir"
    )


def subscription_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Bounded active and paused Agent subscriptions, read from Context rows."""

    candidates = [
        (
            shown.subscription_id,
            *(
                f"{shown.subscription_id} "
                + (
                    f"[{_pause_status_text(record.hold)}] "
                    if page is PAUSED_SUBSCRIPTIONS
                    else ""
                )
                + clip_cell(
                    subscription_line(
                        shown,
                        file_location=_watched_folder(shown.source),
                        timezone_name=zone,
                    ),
                    _SUBSCRIPTION_LINE_CHARS,
                    at_word=True,
                )
                for zone in (reading.timezone_name, None)
            ),
        )
        for page in (PAUSED_SUBSCRIPTIONS, LIVE_SUBSCRIPTIONS)
        for record, shown in agent_subscriptions(reading.rows, page)
    ]
    entries: list[ContextEntry] = []
    used = 0
    for index, (subscription_id, text, plain) in enumerate(candidates):
        if len(entries) >= _SUBSCRIPTION_LIMIT or (
            entries and used + len(plain) > _SUBSCRIPTIONS_CHAR_LIMIT
        ):
            omitted = len(candidates) - index
            entries.append(
                _entry(
                    "subscriptions:omitted",
                    SUBSCRIPTION_KIND,
                    omission_comment(
                        omitted,
                        "subscriptions",
                        next_call("await events.list_subscriptions()"),
                    ),
                )
            )
            break
        used += len(plain)
        entries.append(
            _entry(
                f"sub:{subscription_id}",
                SUBSCRIPTION_KIND,
                text,
                (str(subscription_id),),
                plain=plain,
            )
        )
    return tuple(entries)


def namespace_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """One entry per function, Handle and variable of the shared namespace."""

    rows = reading.rows
    view = latest(rows, NAMESPACE_VIEW)
    head = rows.get(NAMESPACE, "singleton")
    if view is None or head is None or head.code_run_claim_id != view.claim_id:
        return ()
    observation = view.observed() if reading.namespace is None else reading.namespace
    writing: dict[str, list[str]] = {}
    for claim in rows.all(CODE_RUN_CLAIM):
        submission = rows.get(CODE_RUN, str(claim.code_run_id))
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
    for tally in handle_container_tallies(
        observation.handles, observation.flat_handle_container_public_paths
    ):
        entries.append(
            _entry(
                f"handle:{tally.public_path}",
                HANDLE_KIND,
                render_handles_section((), container_tallies=(tally,)),
            )
        )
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


def damaged_subscription_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Each subscription that fires nothing because its own row is damaged."""

    return tuple(
        _entry(
            f"subscription:unreadable:{damage.key}",
            SUBSCRIPTION_KIND,
            f"subscription {damage.key} cannot be read: its stored row is damaged. "
            "It fires nothing and cannot be resumed; "
            f"me.get({damage.key!r}).unsubscribe() removes it, then subscribe again",
        )
        for damage in stopped_by_damage(reading.rows)
    )


def workspace_entry_id(context_id: ContextId) -> str:
    return f"{WORKSPACE_ENTRY_PREFIX}{context_id}"


def workspace_directory_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Each open Workspace of Personal: its name, what it does, what it is for,
    and one line per delegation in progress there.

    Personal's own delegation record says which delegations are open; how far
    each one is comes from the WorkItem in the Workspace's snapshot.
    """

    open_delegations: dict[ContextId, list[WorkItemId]] = {}
    entries = []
    for _number, record in reading.rows.readable(
        DELEGATION, RowPage(lookup=DELEGATION.unfinished)
    ):
        if isinstance(record, StoredRowInvalid):
            entries.append(
                _entry(
                    f"{WORKSPACE_ENTRY_PREFIX}unreadable:{record.key}",
                    WORKSPACE_KIND,
                    f"delegation {record.key} cannot be read: its stored row is damaged",
                )
            )
            continue
        open_delegations.setdefault(record.receiver_context_id, []).append(
            record.work_item_id
        )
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
    """Messages taken past this Agent that no turn has told it of."""

    rows = reading.rows
    counts = rows.counts(INPUT, "untold")
    latest = sorted(
        (number, str(entry.source_message_id), taker)
        for taker in counts
        for number, entry in rows.sound(
            INPUT,
            RowPage(lookup=("untold", taker), limit=_ROUTED_LATEST, newest_first=True),
        )
    )[-_ROUTED_LATEST:]
    if not latest:
        return ()
    lines = [f"{taker}: {count}" for taker, count in counts.items()]
    # The messages themselves are in the tail; this says who took them.
    lines.extend(
        f"  {message} -> {taker.partition(' ')[2]}" for _, message, taker in latest
    )
    return (
        _entry(
            "routed",
            ROUTED_KIND,
            "Routed since your last inference:\n" + "\n".join(lines),
            tuple(message for _, message, _ in latest),
        ),
    )


def initial_workspace_entries(reading: StateReading) -> tuple[ContextEntry, ...]:
    """Paths already present in me.workspace at this Agent's first Inference."""

    listing = reading.initial_workspace
    if listing is None or (
        not listing.entries and not listing.entries_not_listed and not listing.truncated
    ):
        return ()
    lines = [
        "Paths already present in me.workspace when this Agent started "
        "(names and kinds only, not bodies):"
    ]
    lines.extend(f"  {entry.path}" for entry in listing.entries)
    if listing.entries_not_listed:
        lines.append(f"  ... and {listing.entries_not_listed} more not listed")
    if listing.folders_not_opened:
        lines.append(
            f"  (folders not opened, so not counted: {listing.folders_not_opened})"
        )
    if listing.truncated:
        lines.append("  (not everything could be listed)")
    return (_entry("workspace_files", WORKSPACE_FILES_KIND, "\n".join(lines)),)


# The current-state elements in prompt order. Another kind of current fact
# adds its element here.
CURRENT_STATE_ELEMENTS: tuple[StateElement, ...] = (
    lost_work_entries,
    needs_decision_entries,
    work_item_entries,
    running_code_entries,
    card_entries,
    subscription_entries,
    namespace_entries,
    damaged_subscription_entries,
    workspace_directory_entries,
)
VOLATILE_STATE_ELEMENTS: tuple[StateElement, ...] = (
    inbox_entries,
    initial_workspace_entries,
    routed_since_entries,
)


def current_state_entries(
    reading: StateReading,
    elements: tuple[StateElement, ...] = (
        *CURRENT_STATE_ELEMENTS,
        *VOLATILE_STATE_ELEMENTS,
    ),
) -> tuple[ContextEntry, ...]:
    """Every current-state entry as the Runtime renders it, before overrides."""

    return tuple(entry for element in elements for entry in element(reading))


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
    "SUBSCRIPTION_KIND",
    "VARIABLE_KIND",
    "VOLATILE_STATE_ELEMENTS",
    "WORKSPACE_ENTRY_PREFIX",
    "WORKSPACE_FILES_KIND",
    "WORKSPACE_KIND",
    "WORK_ITEM_KIND",
    "StateElement",
    "StateReading",
    "WorkspaceReading",
    "WorkspaceStatus",
    "current_state_entries",
    "overridden",
    "subscription_entries",
    "unanswered_cards",
    "workspace_reading",
]
