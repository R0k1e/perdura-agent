"""Lay out one inference's prompt from the Context's stored sections.

The prompt has five sections: the system section (the Runtime's protocol and
the Context's role), the standing context, the work history, the tail and the
current state, followed by the input this inference took. Every section is
read from the Context's snapshots; no raw record is scanned. The first three
end at the cache breakpoints, so a tail or state edit changes only what
follows them.
"""

import json
from dataclasses import dataclass

from perdura.abi.execution.file_read_capture import FILE_READ_OPERATION
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    operation_outcome_certainty,
)
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_definitions import (
    continued_inference,
    inference_reply_input,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunSettlement,
    ContextInferenceOrigin,
    InferenceContextFull,
)
from perdura.kernel.context.context_editing import context_view
from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.context.context_tail import SETTLEMENT_KIND, fact_entry_id
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    SEGMENT_SEPARATOR,
    AgentPromptSnapshot,
    ContextPrefix,
    ContextSegmentsPrompt,
)
from perdura.kernel.execution.context_state_elements import (
    StateReading,
    WorkspaceReading,
    current_state_entries,
    overridden,
)
from perdura.kernel.run.models import RunRecord
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

EXECUTION_PROTOCOL = """\
You are the Agent responsible for this Context. Answer in the user's language.

How your code runs:
- Each code tool call submits one CodeRun, a task on your own resident event \
loop. Write top-level await directly, and give the call a short title saying \
what the code does.
- The code tool waits for the CodeRun to finish and returns its settlement: \
the value, output, traceback and Operations. A CodeRun that outlasts the wait \
window keeps running in the background, and you are told when it ends.
- Text you write directly is private: only you read it. To speak to anyone, \
send a message from code: from perdura.abi.tool.communication_message import \
CommunicationMessageHandle, send_to_channel, then await \
send_to_channel(channel_id, text, \
reply_to=CommunicationMessageHandle(message_id=message_id)).
- Several CodeRuns may run at once and share one namespace; they switch only \
at await. To change a shared variable across an await, build the new value in \
a local name and assign it once at the end.
- Put CPU-heavy or blocking synchronous calls in await asyncio.to_thread(...).
- Do not write a top-level return: the value of the last expression is shown \
to you. Deliver a WorkItem's result with item.complete(...); when you need to \
judge before going on, raise NeedsDecision(reason).

Example:
    total = sum(row["amount"] for row in rows)
    question = CommunicationMessageHandle(message_id=message_id)
    await send_to_channel(channel_id, f"The total is {total}.", \
reply_to=question)
    total

Your context follows: standing context, work history, the tail (messages, \
code and settlements since your last Maintenance, oldest first) and current \
state; the input at the end names what to handle now. The context is yours to \
edit: in code, me.context.standing, .history, .tail and .state are plain lists of {"id", "kind", "text", "sources"} dicts, with the \
ids shown in brackets. Remove or reorder entries, change their text, or append \
a dict without an id. Prune or fold tail entries and hide state entries you no \
longer need; that shows at your next inference. Standing context and history \
change only in Maintenance, which await me.maintain(reason) asks for. The \
originals stay readable: await me.history(refs=entry["sources"]).

When an action rests on something you read before, say so: pass \
based_on=[file path, URL, entry or r_ id] to the send, delegate, complete or \
other call. If one changed since, the call does nothing and raises StaleSource \
(.reference, .read, .current): read it again and decide anew.

A submission receipt confirms admission only; report a result only after it \
is available. Where download is available, use path = await web.download(url); \
keep download = web.download(url) for a cancellable transfer. Use await \
work.create(goal, done_when=...) to create a WorkItem, await item.start() \
before acting, and await item.complete() when its condition is met. For a \
durable timer, call await events.subscribe with \
events.source.timer.every(seconds, max_fires=...) and a top-level async def \
that takes the event as its action."""

MAINTENANCE_PROTOCOL = (
    "This inference is Maintenance. Rewrite your context so later inferences "
    "start from what matters: move lasting facts, decisions and conventions "
    "into me.context.standing, write what happened into me.context.history, "
    "and remove the tail entries you absorbed. The revision is frozen: your "
    "code's edits of standing, history and tail are staged and publish "
    "together when you end this inference with a reply that calls no tool; "
    "if it fails, nothing changes. Messages that arrive meanwhile stay in the "
    "tail. Edit entries by id, so entries you did not read stay as they are; "
    "what to keep and how to write it is your decision. changed_sources names "
    "entries whose source is no longer what they were written from: read it "
    "again in code, then correct them; me.history(refs=[read_by]) returns the "
    "original record."
)

_PERSONAL_PROTOCOL = (
    " Current state lists each Workspace with what it is doing and how far your"
    " delegations there are. Hand a request to one of them, or to a new one"
    " for a continuing project: agent = await workspace.open(instructions)."
    " item = await agent.delegate(task, returns=...) gives the WorkItem it owns; its"
    " result reaches the person under their request, and await item returns"
    " it to you. The person's follow-ups under a delegated request reach that"
    " Workspace without waking you. To handle a stream of messages without"
    " waking, subscribe events.source.messages(channel=..., sender=...) with an"
    " async action; raise NeedsDecision in it for a message you must see."
)

_WORKSPACE_PROTOCOL = (
    " Where agents.create is available, child = await"
    " agents.create(instructions) makes a helper in this Workspace, and await"
    " child.delegate(task, returns=...) gives it work."
)
_OMITTED_ID_LIMIT = 40


@dataclass(frozen=True)
class ChangedSource:
    """A source that is not what the entries resting on it were written from."""

    source: str
    read: str
    now: str
    entries: tuple[str, ...]
    # The CodeRun that read it, which ``me.history(refs=[...])`` returns.
    read_by: str | None


@dataclass(frozen=True)
class RenderedInference:
    """One inference's prompt, and the tail entries it had to leave out."""

    snapshot: AgentPromptSnapshot
    omitted: tuple[str, ...] = ()


def _render_entries(entries: tuple[ContextEntry, ...]) -> str:
    return SEGMENT_SEPARATOR.join(
        f"[{entry.id} {entry.kind}]\n{entry.text}" for entry in entries
    )


def _render_state(entries: tuple[ContextEntry, ...]) -> str:
    """State ids already name their kind, so only the id frames an entry."""

    return "\n".join(f"[{entry.id}]\n{entry.text}" for entry in entries)


def _section(title: str, body: str) -> str:
    return f"[{title}]\n{body}" if body else f"[{title}]\n(empty)"


def _agent_section(state: ContextState) -> str:
    record = state.record
    text = f"[Agent]\nContext {record.context_id}, role {record.layer.value}."
    if record.layer is AgentRole.PERSONAL:
        return text + _PERSONAL_PROTOCOL
    return text + _WORKSPACE_PROTOCOL


def _omission_line(omitted: tuple[str, ...], *, maintenance: bool) -> str:
    listed = ", ".join(omitted[:_OMITTED_ID_LIMIT])
    if len(omitted) > _OMITTED_ID_LIMIT:
        listed += f" and {len(omitted) - _OMITTED_ID_LIMIT} more"
    if maintenance:
        return (
            f"[Tail continues: {len(omitted)} later entries are not shown on this "
            f"page ({listed}). Read them with me.context.tail in code.]"
        )
    return (
        f"[{len(omitted)} earlier tail entries omitted to fit the context budget: "
        f"{listed}. Read them with me.context.tail or "
        "me.history(refs=...); Maintenance has been requested.]"
    )


def _fit_tail(
    tail: tuple[ContextEntry, ...],
    *,
    fixed: int,
    budget_chars: int | None,
    maintenance: bool,
) -> tuple[tuple[ContextEntry, ...], tuple[str, ...]]:
    """The tail entries that fit; Maintenance keeps the first page, else the newest."""

    if budget_chars is None:
        return tail, ()
    sizes = [len(entry.text) + len(entry.id) + len(entry.kind) + 6 for entry in tail]
    if fixed + sum(sizes) <= budget_chars:
        return tail, ()
    room = budget_chars - fixed
    kept: list[int] = []
    order = range(len(tail)) if maintenance else range(len(tail) - 1, -1, -1)
    for index in order:
        if room - sizes[index] < 0:
            break
        room -= sizes[index]
        kept.append(index)
    keep = set(kept)
    shown = tuple(entry for index, entry in enumerate(tail) if index in keep)
    omitted = tuple(entry.id for index, entry in enumerate(tail) if index not in keep)
    return shown, omitted


def render_inference_prompt(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    *,
    conversation_anchor: MessageId | None = None,
    maintenance: bool = False,
    workspaces: tuple[WorkspaceReading, ...] = (),
    now: OccurredAt | None = None,
    budget_chars: int | None = None,
    changed_sources: tuple[ChangedSource, ...] = (),
) -> RenderedInference:
    """Build the prompt one inference sends, and the Dashboard shows.

    ``budget_chars`` bounds the whole request. Over it, the oldest tail
    entries are left out and named; in Maintenance the first page of the tail
    is kept instead, so Maintenance always runs.
    """

    view = context_view(state, now=now)
    reading = StateReading(
        state, now=now, current_run=run.invocation.run_id, workspaces=workspaces
    )
    current_state = overridden(
        current_state_entries(reading),
        state.context_sections.head.state_overrides,
    )
    staged = state.context_sections.head.maintenance
    tail = staged.tail if maintenance and staged is not None else view.tail
    agent = _agent_section(state)
    standing = _section("Standing context", _render_entries(view.standing))
    history = _section("Work history", _render_entries(view.history))
    state_text = _section("Current state", _render_state(current_state))
    current = (
        _maintenance_input(state, changed_sources)
        if maintenance
        else _current_input(state, run, origin, conversation_anchor=conversation_anchor)
    )
    input_text = f"[Input]\n{current}"
    fixed = sum(
        len(part)
        for part in (
            EXECUTION_PROTOCOL,
            agent,
            standing,
            history,
            state_text,
            input_text,
        )
    )
    shown, omitted = _fit_tail(
        tail, fixed=fixed + 400, budget_chars=budget_chars, maintenance=maintenance
    )
    tail_body = _render_entries(shown)
    if omitted:
        line = _omission_line(omitted, maintenance=maintenance)
        tail_body = (
            SEGMENT_SEPARATOR.join(filter(None, (tail_body, line)))
            if maintenance
            else SEGMENT_SEPARATOR.join(filter(None, (line, tail_body)))
        )
    tail_text = f"[Tail]\n{tail_body}" if tail_body else "[Tail]\n(empty)"
    segments = ContextSegmentsPrompt(
        agent=agent,
        standing=standing,
        history=history,
        volatile=SEGMENT_SEPARATOR.join((tail_text, state_text, input_text)),
    )
    snapshot = AgentPromptSnapshot(
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=EXECUTION_PROTOCOL,
        context_prefix=ContextPrefix(sections=()),
        current_state=None,
        retained_turns=(),
        definition_change_pending=False,
        current_mailbox_content="",
        observation_is_call_result=False,
        current_step_index=None,
        current_inbox_message_ids=(origin.input_message_id,),
        timezone_policy=TimezonePolicy(
            user_timezone=run.configuration.settings.user_timezone
        ),
        current_visible_messages=None,
        window_policy=None,
        namespace_observation=None,
        dashboard_assembly=None,
        context_segments=segments,
    )
    return RenderedInference(snapshot=snapshot, omitted=() if maintenance else omitted)


def _maintenance_input(state: ContextState, sources: tuple[ChangedSource, ...]) -> str:
    staged = state.context_sections.head.maintenance
    requests = () if staged is None else staged.requests
    reasons = [request.reason for request in requests] or ["idle"]
    changed = [reason for reason in reasons if reason.startswith("source changed")]
    body: dict[str, object] = {
        "maintenance": MAINTENANCE_PROTOCOL,
        "reasons": reasons,
        "frozen_version": None if staged is None else staged.frozen_version,
    }
    if changed or sources:
        body["changed_sources"] = [
            *changed,
            *(
                {
                    "source": item.source,
                    "read": item.read,
                    "now": item.now,
                    "entries": list(item.entries),
                    **({} if item.read_by is None else {"read_by": item.read_by}),
                }
                for item in sources
            ),
        ]
    return json.dumps(body, ensure_ascii=False)


def _inbox_input(state: ContextState, message_id: MessageId) -> dict[str, object]:
    """One Inbox frame as the model reads it: its kind and committed body."""

    frame = state.inbox.frame(message_id)
    return {
        "kind": str(frame.meta.name),
        "message_id": str(message_id),
        "body": frame.payload,
    }


def _current_input(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    *,
    conversation_anchor: MessageId | None,
) -> str:
    """The input this inference took, shaped by what kind of input it is."""

    current: dict[str, object]
    answered = state.original_invocation(run)
    original = inference_reply_input(
        state,
        origin.input_message_id if conversation_anchor is None else conversation_anchor,
    )
    if answered.communication_origin is not None:
        if original is not None:
            # Its text is in the tail, under the same message id.
            current = {
                "message_id": str(original.message_id),
                "channel_id": str(original.channel_id),
            }
        else:
            current = {"message": _inbox_input(state, origin.input_message_id)}
    elif state.is_opening_input(origin.input_message_id):
        # The Context was just opened: its instructions, above, are the input.
        current = {"opening": {"message_id": str(origin.input_message_id)}}
    elif (continued := continued_inference(state, origin.input_message_id)) is not None:
        current = _continued_input(state, origin, continued)
    else:
        current = _wake_input(state, origin)
    if (
        conversation_anchor is not None
        and answered.communication_origin is None
        and original is not None
    ):
        current["conversation"] = {
            "channel_id": str(original.channel_id),
            "message_id": str(original.message_id),
        }
    return json.dumps(current, ensure_ascii=False)


def _continued_input(
    state: ContextState,
    origin: ContextInferenceOrigin,
    continued: InferenceContextFull,
) -> dict[str, object]:
    """The input whose work an inference that ran full left unfinished."""

    message_id = continued.input_message_id
    work: dict[str, object]
    if (original := inference_reply_input(state, message_id)) is not None:
        work = {
            "message_id": str(original.message_id),
            "channel_id": str(original.channel_id),
        }
    elif state.is_opening_input(message_id):
        work = {"opening": {"message_id": str(message_id)}}
    elif message_by_id(state.communication, message_id) is not None:
        work = {"message": _inbox_input(state, message_id)}
    else:
        work = _wake_input(
            state, origin.model_copy(update={"input_message_id": message_id})
        )
    return {
        "continue": work,
        "note": (
            "You were working on this input when your context became full. What "
            "your code did is recorded in your context; go on from there and do "
            "not do it again."
        ),
    }


def _wake_input(
    state: ContextState, origin: ContextInferenceOrigin
) -> dict[str, object]:
    frame = state.inbox.frame(origin.input_message_id)
    if frame.meta.name == CONTEXT_METADATA_CHANGED:
        revised = ContextMetadataChanged.model_validate(frame.payload)
        return {
            "instructions_revision": {
                "previous_instructions": revised.previous_instructions,
                "instructions": revised.instructions,
            }
        }
    if frame.meta.name in CALL_END_MESSAGE_NAMES:
        # A call waited for an approval longer than its code lived.
        ended = _inbox_input(state, origin.input_message_id)
        operation = (
            state.operations.get(OperationId(str(frame.payload["operation_id"])))
            if isinstance(frame.payload, dict)
            else None
        )
        if operation is None or not isinstance(
            operation.origin, CodeRunOperationOrigin
        ):
            raise ValueError("A call's end requires the recorded call of its CodeRun")
        return {
            "call_settled": {
                "name": operation.request.name,
                "code_run": str(operation.origin.claim_message_id),
                "code_ended": True,
                "outcome": operation.outcome,
                **ended,
            }
        }
    if frame.meta.name != CODE_RUN_SETTLED:
        # A handle result, a child's result, a cross-Agent message: one typed
        # input, shown as it was committed.
        return {"input": _inbox_input(state, origin.input_message_id)}
    settlement = CodeRunSettlement.model_validate(frame.payload)
    if settlement.decision is not None:
        decision: dict[str, object] = {
            "code_decision": settlement.decision.model_dump(mode="json")
        }
        claimed = (
            None
            if settlement.claimed_message_id is None
            else message_by_id(state.communication, settlement.claimed_message_id)
        )
        if claimed is not None:
            # A subscription handed over the message it claimed. Its text is
            # in the tail, under the same message id.
            decision["message"] = {
                "message_id": str(claimed.message_id),
                "channel_id": str(claimed.channel_id),
            }
        return decision
    code_run = str(settlement.claim.code_run_id)
    current: dict[str, object] = {
        "code_run_settled": code_run,
        "outcome": settlement.outcome.value,
        "tail_entry": fact_entry_id(SETTLEMENT_KIND, code_run),
    }
    if settlement.outcome in {CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED}:
        current["recent_operations"] = [
            {
                "name": operation.request.name,
                "operation_id": operation.operation_id,
                "terminal_message_id": operation.terminal_message_id,
                "certainty": operation_outcome_certainty(
                    operation.phase, operation.outcome
                ),
                "outcome": operation.outcome,
                **(
                    {"waits_for_approval": True}
                    if operation.authorization is not None
                    and operation.phase is OperationPhase.REQUEST_COMMITTED
                    else {}
                ),
            }
            for operation in state.operations.recent_of_code_run(
                settlement.claim.claim_id, limit=16
            )
            if operation.request.name != FILE_READ_OPERATION
        ]
    return current


__all__ = [
    "EXECUTION_PROTOCOL",
    "MAINTENANCE_PROTOCOL",
    "ChangedSource",
    "RenderedInference",
    "render_inference_prompt",
]
