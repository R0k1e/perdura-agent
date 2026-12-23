"""Keep the context sections current as each fact commits.

Called once for every committed Context message, in the same transaction:
a message, the model's own closing text, submitted code and its settlement
append to the tail; a Maintenance inference's admission freezes a staged
revision and its end publishes or discards it; a WorkItem milestone, or a
change of a WorkItem an entry cites, asks for Maintenance. Nothing here reads
raw records: every input is the committed message or the current state.
"""

from __future__ import annotations

import json

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.workdir import attachment_relative_path
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceContextFull,
    InferenceNote,
    InferencePhase,
)
from perdura.kernel.context.context_sections import (
    BUDGET_REASON_PREFIX,
    MAINTENANCE_REASON_CHARS,
    MAINTENANCE_REQUEST_LIMIT,
    ContextEntry,
    ContextSections,
    MaintenanceRequest,
    StagedMaintenance,
    context_entry_id,
)
from perdura.kernel.context.inference_admission import InferenceAdmitted
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.received_message import ContextMessageReceived
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_CANCELLED, WORK_UPDATED
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.kernel.delivery.messages import DeliveryAbandoned, DeliverySucceeded
from perdura.kernel.delivery.transform import native_delivery_projection
from perdura.kernel.inbox.inputs import conversation_input
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_position
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import MessageId, OperationId, RunId

MESSAGE_KIND = "message"
THOUGHT_KIND = "thought"
CODE_KIND = "code"
SETTLEMENT_KIND = "settlement"
_SUBMITTED = "code_run.submitted"
_SETTLED = "code_run.settled"
_INFERENCE_ENDED = "inference.reply_recorded"


def fact_entry_id(kind: str, source: str) -> str:
    """The id of the tail entry one committed fact appends."""

    return context_entry_id("tail", kind, source)


def _sender(state: ContextState, posted: PostedCommunicationMessage) -> str:
    context_id = state.record.context_id
    sender = posted.sender_endpoint_id
    if sender == context_endpoint_id(context_id):
        return "you"
    if sender == dashboard_endpoint_id(context_id):
        return "user"
    parent = state.record.parent_context_id
    if parent is not None and sender == context_endpoint_id(parent):
        return "parent"
    return str(sender)


def message_entry(
    state: ContextState, posted: PostedCommunicationMessage
) -> ContextEntry:
    content = posted.content
    body = (
        content.text
        if isinstance(content, TextMessageContent)
        else json.dumps(content.model_dump(mode="json"), ensure_ascii=False)
    )
    head = f"{posted.message_id} from {_sender(state, posted)}"
    if posted.channel_id != operator_channel_id(state.record.context_id):
        # The Context's own conversation is the rule; its channel id, which
        # the input names, is not repeated on every message.
        head += f" in {posted.channel_id}"
    if posted.reply_to is not None:
        head += f", replying to {posted.reply_to}"
    if posted.attachments:
        head += ", attached " + ", ".join(
            f"me.agentdir / {attachment_relative_path(str(item.resource_id), item.name)!r}"
            for item in posted.attachments
        )
    return ContextEntry(
        id=fact_entry_id(MESSAGE_KIND, str(posted.message_id)),
        kind=MESSAGE_KIND,
        text=f"{head}:\n{body}",
        sources=(str(posted.message_id),),
    )


def _note_entry(note: InferenceNote) -> ContextEntry:
    return ContextEntry(
        id=fact_entry_id(THOUGHT_KIND, str(note.inference_id)),
        kind=THOUGHT_KIND,
        text=note.text,
        sources=(str(note.inference_id),),
    )


def _code_entry(submission: CodeRunSubmission) -> ContextEntry:
    head = str(submission.code_run_id)
    if submission.title is not None:
        head += f" {json.dumps(submission.title, ensure_ascii=False)}"
    return ContextEntry(
        id=fact_entry_id(CODE_KIND, str(submission.code_run_id)),
        kind=CODE_KIND,
        text=f"{head}\n{submission.canonical_code}",
        sources=(str(submission.code_run_id),),
    )


def settlement_text(settlement: CodeRunSettlement) -> str:
    lines = [f"{settlement.claim.code_run_id} {settlement.outcome.value}"]
    if settlement.value_excerpt is not None:
        lines.append(f"value: {settlement.value_excerpt}")
    if settlement.stdout_tail:
        lines.append(f"stdout:\n{settlement.stdout_tail}")
    if settlement.stderr_tail:
        lines.append(f"stderr:\n{settlement.stderr_tail}")
    if settlement.traceback:
        lines.append(settlement.traceback)
    elif settlement.detail and settlement.outcome.value != "succeeded":
        lines.append(settlement.detail)
    if settlement.decision is not None:
        lines.append(f"needs decision: {settlement.decision.reason}")
    for operation in settlement.operations:
        outcome = (
            "waits for an approval, which continues it without this code"
            if operation.waits_for_approval
            else "unknown"
            if operation.outcome is None
            else operation.outcome.value
        )
        lines.append(f"operation {operation.name}: {outcome}")
    if settlement.context_notes:
        lines.append("context: " + " ".join(settlement.context_notes))
    return "\n".join(lines)


def _settlement_entry(settlement: CodeRunSettlement) -> ContextEntry:
    return ContextEntry(
        id=fact_entry_id(SETTLEMENT_KIND, str(settlement.claim.code_run_id)),
        kind=SETTLEMENT_KIND,
        text=settlement_text(settlement),
        sources=(str(settlement.claim.code_run_id),),
    )


def _is_maintenance_inference(
    state: ContextState, origin: ContextInferenceOrigin
) -> bool:
    admission = state.code_runs.inference_admission(origin.operation_id)
    if admission is not None:
        return admission.maintenance
    staged = state.context_sections.head.maintenance
    return staged is not None and staged.matches(
        origin.run_id, inference_id=origin.operation_id
    )


def seeded_sections(state: ContextState) -> ContextSections:
    """The sections of a Context that held history before they existed.

    Standing context and work history come from its latest Maintenance
    revision; the tail is the text it received after that revision. A Context
    created since seeds empty.
    """

    sections = state.context_sections
    if sections.head.seeded:
        return sections
    standing: tuple[ContextEntry, ...] = ()
    history: tuple[ContextEntry, ...] = ()
    boundaries: dict[str, str] = {}
    maintained = legacy_steps.maintained_history(state)
    if maintained is not None:
        boundaries = {
            str(item.channel_id): str(item.through_message_id)
            for item in maintained.boundaries()
        }
        if maintained.edit is not None:
            standing = tuple(
                ContextEntry(
                    id=context_entry_id("seed", "standing", entry.id),
                    kind="fact",
                    text=entry.text,
                    sources=tuple(str(item) for item in entry.sources),
                )
                for entry in maintained.edit.standing_context
            )
            history = tuple(
                ContextEntry(
                    id=context_entry_id("seed", "history", entry.id),
                    kind="history",
                    text=entry.text,
                    sources=tuple(str(item) for item in entry.sources),
                )
                for entry in maintained.edit.history
            )
        else:
            history = tuple(
                ContextEntry(
                    id=context_entry_id("seed", "history", str(index)),
                    kind="history",
                    text=text,
                )
                for index, text in enumerate(maintained.entries)
                if text
            )
    reached = {channel: False for channel in boundaries}
    tail: list[ContextEntry] = []
    for posted in state.communication.all_messages():
        channel = str(posted.channel_id)
        if channel in boundaries and not reached[channel]:
            if str(posted.message_id) == boundaries[channel]:
                reached[channel] = True
            continue
        tail.append(message_entry(state, posted))
    return ContextSections(
        head=sections.head.model_copy(update={"seeded": True}),
        standing=standing,
        history=history,
        tail=tuple(tail),
    )


def _open_maintenance(
    sections: ContextSections,
    run_id: RunId | None = None,
    *,
    inference_id: OperationId | None = None,
) -> ContextSections:
    head = sections.head
    staged = StagedMaintenance(
        run_id=run_id,
        inference_id=inference_id,
        requests=head.requests,
        frozen_version=head.version,
        frozen_tail=tuple(entry.id for entry in sections.tail),
        standing=sections.standing,
        history=sections.history,
        tail=sections.tail,
    )
    return sections.model_copy(
        update={"head": head.model_copy(update={"maintenance": staged, "requests": ()})}
    )


def publish_maintenance(sections: ContextSections) -> ContextSections:
    """Publish a finished Maintenance revision in one step.

    The staged standing context and work history replace the live ones. The
    tail keeps the staged form of each frozen entry still present, every
    entry the Maintenance added, and every entry appended after the freeze.
    """

    staged = sections.head.maintenance
    if staged is None:
        return sections
    frozen = set(staged.frozen_tail)
    current = {entry.id: entry for entry in sections.tail}
    tail: list[ContextEntry] = []
    for entry in staged.tail:
        if entry.id not in frozen:
            tail.append(entry)
            continue
        live = current.get(entry.id)
        if live is None:
            continue
        tail.append(entry if entry.version > staged.frozen_version else live)
    staged_ids = {entry.id for entry in staged.tail}
    tail.extend(
        entry
        for entry in sections.tail
        if entry.id not in frozen and entry.id not in staged_ids
    )
    published, version = sections.bumped()
    return published.model_copy(
        update={
            "standing": staged.standing,
            "history": staged.history,
            "tail": tuple(tail),
            "head": published.head.model_copy(
                update={"maintenance": None, "published_version": version}
            ),
        }
    )


def discard_maintenance(sections: ContextSections) -> ContextSections:
    """Drop a failed or interrupted Maintenance revision; its requests return.

    A request starts Maintenance by itself only once, so a returned one waits
    for the Context to go idle. A budget request is dropped instead: the next
    inference still over budget asks again, under a new identity.
    """

    staged = sections.head.maintenance
    if staged is None:
        return sections
    head = sections.head
    return sections.model_copy(
        update={
            "head": head.model_copy(
                update={
                    "maintenance": None,
                    "requests": (
                        *(
                            request.model_copy(update={"urgent": False})
                            for request in staged.requests
                            if not request.reason.startswith(BUDGET_REASON_PREFIX)
                        ),
                        *head.requests,
                    )[-MAINTENANCE_REQUEST_LIMIT:],
                    "budget_requested_for": None,
                }
            )
        }
    )


def _work_requests(
    state: ContextState, sections: ContextSections, message: Message
) -> ContextSections:
    work_item_id = getattr(message.data, "work_item_id", None)
    if work_item_id is None:
        return sections
    name = message.meta.name
    if name in {WORK_COMPLETED, WORK_CANCELLED}:
        sections = sections.requested(
            MaintenanceRequest(
                request_id=message.meta.id,
                reason=f"milestone: WorkItem {work_item_id} {str(name).split('.')[-1]}",
                at=message.meta.at,
            )
        )
    citing = [
        entry.id
        for entry in (*sections.standing, *sections.history)
        if str(work_item_id) in entry.sources
    ]
    if citing and name in {WORK_COMPLETED, WORK_CANCELLED, WORK_UPDATED}:
        sections = sections.requested(
            MaintenanceRequest(
                request_id=MessageId(f"{message.meta.id}:source"),
                reason=(
                    f"source changed: WorkItem {work_item_id}, cited by "
                    + ", ".join(citing)
                ),
                at=message.meta.at,
            )
        )
    del state
    return sections


def record_context_section_facts(state: ContextState, message: Message) -> ContextState:
    """The state after one committed message, with its sections kept current."""

    sections = seeded_sections(state)
    name = str(message.meta.name)
    data = message.data
    if message.meta.name == MESSAGE_POSTED or isinstance(data, ContextMessageReceived):
        posted = message_by_id(
            state.communication,
            data.source_message_id
            if isinstance(data, ContextMessageReceived)
            else message.meta.id,
        )
        if posted is not None:
            sections = sections.appended(message_entry(state, posted))
    elif isinstance(data, DeliverySucceeded | DeliveryAbandoned) and (
        conversation_input(state, message.meta.id) is not None
    ):
        sections = sections.appended(
            ContextEntry(
                id=fact_entry_id("delivery", str(message.meta.id)),
                kind="delivery",
                text=f"{name}: "
                + json.dumps(
                    native_delivery_projection(message, state).data, ensure_ascii=False
                ),
                sources=(str(data.message_id),),
            )
        )
    elif name == _INFERENCE_ENDED:
        origin = getattr(data, "inference_origin", None)
        note = next(
            (
                item
                for item in reversed(state.code_runs.notes)
                if item.inference_id == getattr(data, "inference_id", None)
            ),
            None,
        )
        if note is not None and (
            origin is None or not _is_maintenance_inference(state, origin)
        ):
            sections = sections.appended(_note_entry(note))
    elif name == _SUBMITTED and isinstance(data, CodeRunSubmission):
        origin = data.inference_origin
        if origin is not None and not _is_maintenance_inference(state, origin):
            sections = sections.appended(_code_entry(data))
    elif name == _SETTLED and isinstance(data, CodeRunSettlement):
        code_entry = fact_entry_id(CODE_KIND, str(data.claim.code_run_id))
        if data.wakes or any(entry.id == code_entry for entry in sections.tail):
            sections = sections.appended(_settlement_entry(data))
    elif isinstance(data, InferenceContextFull):
        sections = sections.requested(
            MaintenanceRequest(
                request_id=data.maintenance_request_id,
                reason=f"{BUDGET_REASON_PREFIX}: {data.reason}"[
                    :MAINTENANCE_REASON_CHARS
                ],
                at=message.meta.at,
                urgent=True,
            )
        )
    elif isinstance(data, InferenceAdmitted):
        admission = data.admission
        if admission.maintenance and sections.head.maintenance is None:
            sections = _open_maintenance(
                sections, inference_id=admission.origin.operation_id
            )
    elif isinstance(data, RunAdmitted):
        run = data.run
        if is_idle_maintenance(run.invocation) and sections.head.maintenance is None:
            sections = _open_maintenance(sections, run.invocation.run_id)
    else:
        sections = _work_requests(state, sections, message)
    staged = sections.head.maintenance
    if staged is not None:
        admission = (
            state.code_runs.inference_admission(staged.inference_id)
            if staged.inference_id is not None
            else None
            if staged.run_id is None
            else state.code_runs.admission_for_legacy_run(staged.run_id)
        )
        if admission is not None and admission.lifecycle is not None:
            if admission.lifecycle.phase is InferencePhase.SUCCEEDED:
                sections = publish_maintenance(sections)
            elif admission.lifecycle.phase is not InferencePhase.QUEUED:
                sections = discard_maintenance(sections)
        else:
            position = (
                None if staged.run_id is None else run_position(state, staged.run_id)
            )
            if position is not None:
                phase = legacy_runs.run_at(state, position).phase
                if phase is RunPhase.SUCCEEDED:
                    sections = publish_maintenance(sections)
                elif phase in SETTLED_RUN_PHASES:
                    sections = discard_maintenance(sections)
    if sections == state.context_sections:
        return state
    return state.model_copy(update={"context_sections": sections})


__all__ = [
    "CODE_KIND",
    "MESSAGE_KIND",
    "SETTLEMENT_KIND",
    "THOUGHT_KIND",
    "discard_maintenance",
    "fact_entry_id",
    "message_entry",
    "publish_maintenance",
    "record_context_section_facts",
    "seeded_sections",
    "settlement_text",
]
