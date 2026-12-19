"""Assemble one native inference's prompt from the Context's state snapshot.

The prompt is laid out as the system protocol, the Context's maintained
prefix, then the current state and the conversation tail with the input this
inference took. Everything is read from `ContextState`; no raw record is
scanned.
"""

import json
from collections.abc import Callable

from perdura.abi.execution.syscall import operation_outcome_certainty
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_definitions import inference_reply_input
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    CodeRunSettlement,
    ContextInferenceOrigin,
    NamespaceView,
)
from perdura.kernel.context.conversation import InputClaimKind
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    handle_container_tallies,
    render_functions_section,
    render_handles_section,
    render_variables_section,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    StateSegmentForm,
)
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintainedContextHistory,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
)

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

A submission receipt confirms admission only; report a result only after it \
is available. Where download is available, use path = await web.download(url); \
keep download = web.download(url) for a cancellable transfer. Use await \
work.create(goal, done_when=...) to create a WorkItem, await item.start() \
before acting, and await item.complete() when its condition is met. For a \
durable timer, call await events.subscribe with \
events.source.timer.every(seconds, max_fires=...) and a top-level async def \
that takes the event as its action. Use await \
me.context.history(limit=20) for read-only execution history in this Context; \
pass next_before as before to read older entries."""

_MAINTENANCE_PROTOCOL = (
    " For Maintenance, edit args['standing_context'] and args['history'], then"
    " return args. Each list entry has id, text, sources and an optional"
    " channel_id. Move, edit, add or delete entries. History is one editable"
    " page. Retained entries outside this page stay unchanged and become"
    " editable in later revisions. Use a unique string ID for a new entry."
    " Sources must be original message IDs from the entry's frozen channel."
)

_PERSONAL_PROTOCOL = (
    " Hand a request to a Workspace from the Workspaces list, or to a new one"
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


def render_inference_prompt(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    *,
    history_limit: int,
    conversation_anchor: MessageId | None = None,
    maintenance_input: MaintainedContextHistory | None = None,
    workspaces: tuple[dict[str, str], ...] = (),
    now: OccurredAt | None = None,
) -> AgentPromptSnapshot:
    """Build the prompt one native inference sends, and the Dashboard shows.

    ``now`` dates the running time of each running CodeRun.
    """

    owner = state.record.context_id
    original = inference_reply_input(
        state,
        origin.input_message_id if conversation_anchor is None else conversation_anchor,
    )
    channel = operator_channel_id(owner) if original is None else original.channel_id
    maintained = state.maintained_history
    first_visible = _first_visible(state, run, origin, channel)
    conversation = (
        ()
        if maintenance_input is not None
        else _conversation(
            state,
            run,
            origin,
            channel=channel,
            requester=(
                dashboard_endpoint_id(owner)
                if original is None
                else original.sender_endpoint_id
            ),
            first_visible=first_visible,
            limit=history_limit,
        )
    )
    current = _current_input(
        state, run, origin, original=original, maintenance_input=maintenance_input
    )
    if (
        conversation_anchor is not None
        and run.invocation.communication_origin is None
        and original is not None
    ):
        current["conversation"] = {
            "channel_id": str(original.channel_id),
            "message_id": str(original.message_id),
        }
    protocol = EXECUTION_PROTOCOL
    if maintenance_input is not None:
        protocol += _MAINTENANCE_PROTOCOL
    elif state.record.layer is AgentRole.PERSONAL:
        protocol += _PERSONAL_PROTOCOL
    else:
        protocol += _WORKSPACE_PROTOCOL
    return AgentPromptSnapshot(
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=protocol,
        context_prefix=ContextPrefix(
            sections=()
            if maintained is None or not first_visible
            else _maintained_prefix(state, channel)
        ),
        current_state=_current_state(state, now, run, workspaces),
        retained_turns=(),
        definition_change_pending=False,
        current_mailbox_content=json.dumps(
            {
                "instructions": state.record.instructions,
                "conversation": list(conversation),
                "work_items": [
                    {
                        "context_id": str(item.context_id),
                        "work_item_id": str(item.work_item_id),
                        "goal": item.goal,
                        "phase": item.phase.value,
                        **(
                            {}
                            if item.delegation is None
                            else {
                                "delegated_by": None
                                if item.delegation.delegator_context_id is None
                                else str(item.delegation.delegator_context_id),
                                **(
                                    {}
                                    if item.delegation.returns is None
                                    else {"returns": item.delegation.returns}
                                ),
                                **(
                                    {}
                                    if item.delegation.inputs is None
                                    else {"inputs": item.delegation.inputs}
                                ),
                            }
                        ),
                        **(
                            {}
                            if item.waiting_for is None
                            else {
                                "waiting_for": item.waiting_for.model_dump(mode="json")
                            }
                        ),
                    }
                    for item in state.work.open_items(owner)
                ],
                **current,
            },
            ensure_ascii=False,
        ),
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
    )


def _first_visible(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    channel: ChannelId,
) -> int:
    """The index of the first message after the maintained range, or 0."""

    maintained = state.maintained_history
    through = None if maintained is None else maintained.through(channel)
    if through is None:
        return 0
    before_input = run.invocation.communication_origin is None
    for index, message in enumerate(state.communication.messages):
        if not before_input and message.message_id == origin.input_message_id:
            return 0
        if message.message_id == through:
            return index + 1
    return 0


def _conversation(
    state: ContextState,
    run: RunRecord,
    origin: ContextInferenceOrigin,
    *,
    channel: ChannelId,
    requester: EndpointId,
    first_visible: int,
    limit: int,
) -> tuple[dict[str, str], ...]:
    """The newest conversation before this input, oldest first.

    Messages on this conversation's Channel and the Agent's own notes are
    interleaved by the time they were committed.
    """

    context_endpoint = context_endpoint_id(state.record.context_id)
    messages = state.communication.messages
    before_input = run.invocation.communication_origin is None
    cutoff = None
    rows: list[tuple[float, dict[str, str]]] = []
    for index in range(len(messages) - 1, first_visible - 1, -1):
        message = messages[index]
        if message.message_id == origin.input_message_id:
            before_input = True
            cutoff = float(message.occurred_at)
            continue
        if (
            not before_input
            or message.channel_id != channel
            or not isinstance(message.content, TextMessageContent)
        ):
            continue
        if message.sender_endpoint_id == context_endpoint:
            role = "assistant"
        elif message.sender_endpoint_id == requester:
            role = "user"
        else:
            continue
        rows.append(
            (float(message.occurred_at), {"role": role, "text": message.content.text})
        )
    oldest = (
        float(messages[first_visible].occurred_at)
        if first_visible and first_visible < len(messages)
        else None
    )
    for note in state.code_runs.notes:
        at = float(note.at)
        if (cutoff is not None and at > cutoff) or (oldest is not None and at < oldest):
            continue
        rows.append((at, {"role": "note", "text": note.text}))
    rows.sort(key=lambda row: row[0])
    return tuple(row for _, row in rows[-limit:]) if limit > 0 else ()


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
    original: PostedCommunicationMessage | None,
    maintenance_input: MaintainedContextHistory | None,
) -> dict[str, object]:
    """The input this inference took, shaped by what kind of input it is."""

    if maintenance_input is not None:
        return {
            "maintenance": maintenance_input.entries
            if maintenance_input.edit is None
            else maintenance_input.edit.model_dump(mode="json")
        }
    if run.invocation.communication_origin is not None:
        if original is not None and isinstance(original.content, TextMessageContent):
            return {
                "user_message": original.content.text,
                "message_id": str(original.message_id),
                "channel_id": str(original.channel_id),
            }
        return {"message": _inbox_input(state, origin.input_message_id)}
    if state.is_opening_input(origin.input_message_id):
        # The Context was just opened: its instructions, already above, are the input.
        return {"opening": {"message_id": str(origin.input_message_id)}}
    frame = state.inbox.frame(origin.input_message_id)
    if frame.meta.name == CONTEXT_METADATA_CHANGED:
        revised = ContextMetadataChanged.model_validate(frame.payload)
        return {
            "instructions_revision": {
                "previous_instructions": revised.previous_instructions,
                "instructions": revised.instructions,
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
        if claimed is not None and isinstance(claimed.content, TextMessageContent):
            # A subscription handed over the message it claimed.
            decision["message"] = {
                "message_id": str(claimed.message_id),
                "channel_id": str(claimed.channel_id),
                "text": claimed.content.text,
            }
        return decision
    current: dict[str, object] = {
        "code_outcome": settlement.model_dump(
            mode="json",
            include={
                "outcome",
                "detail",
                "value_excerpt",
                "stdout_tail",
                "stderr_tail",
                "traceback",
                "stopped_at",
            },
            exclude_defaults=True,
        )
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
            }
            for operation in state.operations.recent_of_code_run(
                settlement.claim.claim_id, limit=16
            )
        ]
    return current


def _maintained_prefix(
    state: ContextState, channel: ChannelId
) -> tuple[AgentDataPlaneSection, ...]:
    """The maintained standing context and history, ahead of what changes."""

    maintained = state.maintained_history
    if maintained is None:
        return ()
    edit = maintained.edit
    sections: tuple[AgentDataPlaneSection, ...] = ()
    if edit is not None:
        sections = (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Maintained standing context",
                body=json.dumps(
                    [
                        entry.model_dump(mode="json")
                        for entry in edit.standing_context
                        if entry.channel_id is None or entry.channel_id == channel
                    ],
                    ensure_ascii=False,
                ),
                placement=SectionPlacement.DEFINITION,
            ),
        )
    return (
        *sections,
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT,
            title="Maintained conversation history",
            body=json.dumps(
                maintained.entries
                if edit is None
                else [
                    entry.model_dump(mode="json")
                    for entry in tuple(
                        entry
                        for entry in edit.history
                        if entry.channel_id is None or entry.channel_id == channel
                    )[-MAINTENANCE_HISTORY_LIMIT:]
                ],
                ensure_ascii=False,
            ),
            placement=SectionPlacement.DEFINITION,
        ),
    )


def _current_state(
    state: ContextState,
    now: OccurredAt | None,
    run: RunRecord | None = None,
    workspaces: tuple[dict[str, str], ...] = (),
) -> CurrentState | None:
    """The running CodeRuns, the resident namespace, and where input went.

    Personal also sees its Workspace directory and what was routed without
    waking it since its last inference.
    """

    sections = (
        *_running_code(state, now),
        *_namespace(state),
        *_workspace_directory(state, workspaces),
        *_routed_since(state, run),
    )
    if not sections:
        return None
    return CurrentState(
        sections=sections,
        form=StateSegmentForm.FULL,
        full_sections=sections,
    )


# How many routed messages the routed-since section quotes.
_ROUTED_LATEST = 5


def _workspace_directory(
    state: ContextState, workspaces: tuple[dict[str, str], ...]
) -> tuple[AgentDataPlaneSection, ...]:
    """Each open Workspace with what it is for and the work delegated to it."""

    if not workspaces:
        return ()
    open_delegations: dict[str, int] = {}
    for record in state.delegations:
        if record.outcome is None:
            receiver = str(record.receiver_context_id)
            open_delegations[receiver] = open_delegations.get(receiver, 0) + 1
    rows = []
    for workspace in workspaces:
        context_id = workspace["context_id"]
        about = " ".join(workspace.get("instructions", "").split())[:120]
        row = f"{context_id}  {json.dumps(about, ensure_ascii=False)}"
        delegated = open_delegations.get(context_id, 0)
        if delegated:
            row += f"  open delegations {delegated}"
        rows.append(row)
    return (
        AgentDataPlaneSection(
            kind="workspace_directory",
            title="Workspaces",
            body="\n".join(rows),
            placement=SectionPlacement.STATE,
        ),
    )


def _routed_since(
    state: ContextState, run: RunRecord | None
) -> tuple[AgentDataPlaneSection, ...]:
    """Messages routed or claimed without waking this Agent since it last ran."""

    previous = next(
        (
            item.transitioned_at
            for item in reversed(state.runs)
            if run is None or item.invocation.run_id != run.invocation.run_id
            if item.transitioned_at is not None
        ),
        None,
    )
    routed = []
    for item in state.conversation_inputs:
        if item.claimed_by is None or item.claimed_by.kind is InputClaimKind.CODE:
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
    for claim, posted in routed[-_ROUTED_LATEST:]:
        text = (
            posted.content.text
            if isinstance(posted.content, TextMessageContent)
            else ""
        )
        excerpt = " ".join(text.split())[:80]
        rows.append(
            f"  {posted.message_id} -> {claim.consumer_id} "
            f"{json.dumps(excerpt, ensure_ascii=False)}"
        )
    return (
        AgentDataPlaneSection(
            kind="routed_since",
            title="Routed since your last turn",
            body="\n".join(rows),
            placement=SectionPlacement.STATE,
        ),
    )


def _running_code(
    state: ContextState, now: OccurredAt | None
) -> tuple[AgentDataPlaneSection, ...]:
    queue = state.code_runs
    rows: list[str] = []
    for claim in queue.running:
        submission = queue.submission(claim.code_run_id)
        row = str(claim.code_run_id)
        if submission is None:
            rows.append(row)
            continue
        if submission.title is not None:
            row += f" {json.dumps(submission.title, ensure_ascii=False)}"
        if now is not None and submission.submitted_at is not None:
            elapsed = max(0, int(float(now) - float(submission.submitted_at)))
            row += f"  running {elapsed}s"
        if submission.write_names:
            row += f"  writes {', '.join(submission.write_names)}"
        rows.append(row)
    if not rows:
        return ()
    return (
        AgentDataPlaneSection(
            kind="running_code",
            title="Running code",
            body="\n".join(rows),
            placement=SectionPlacement.STATE,
        ),
    )


def _namespace(state: ContextState) -> tuple[AgentDataPlaneSection, ...]:
    view = state.code_runs.namespace_view
    head = state.namespace_head
    if view is None or head is None or head.code_run_claim_id != view.claim_id:
        return ()
    observation = view.observed()
    annotate = _writer_annotation(state, view)
    sections: list[AgentDataPlaneSection] = []
    if observation.functions:
        sections.append(
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                body=render_functions_section(observation.functions, annotate=annotate),
                placement=SectionPlacement.STATE,
            )
        )
    if observation.handles:
        sections.append(
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.HANDLES,
                title="Handles",
                body=render_handles_section(
                    observation.handles,
                    flat_handle_container_public_paths=(
                        observation.flat_handle_container_public_paths
                    ),
                    container_tallies=handle_container_tallies(
                        observation.handles,
                        observation.flat_handle_container_public_paths,
                    ),
                ),
                placement=SectionPlacement.STATE,
            )
        )
    variables = render_variables_section(observation, annotate=annotate)
    if variables:
        sections.append(
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.VARIABLES,
                title="Variables",
                body=variables,
                placement=SectionPlacement.STATE,
            )
        )
    return tuple(sections)


def _writer_annotation(
    state: ContextState, view: NamespaceView
) -> Callable[[str, str | None], str]:
    """Name the CodeRun that last wrote a name, and any running one writing it."""

    queue = state.code_runs
    writing: dict[str, list[str]] = {}
    for claim in queue.running:
        submission = queue.submission(claim.code_run_id)
        if submission is None:
            continue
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

    return annotate
