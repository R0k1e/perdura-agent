"""Record each request to a model before it is sent."""

import json
from collections.abc import Mapping, Sequence

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import LLMMessage, PromptCacheDirective
from perdura.app.code_run_submission import CodeSubmissionWriter
from perdura.kernel.context.context_sections import (
    ContextEntry,
    PromptChange,
    PromptRoom,
    PromptSending,
)
from perdura.kernel.context.inference_prompt_record import (
    RECORD_INFERENCE_PROMPT,
    InferencePromptPurpose,
    InferencePromptRecorded,
    PromptParts,
    RecordInferencePrompt,
    prompt_revision,
)
from perdura.kernel.execution.agent_prompt import SEGMENT_SEPARATOR, AgentPromptSnapshot
from perdura.kernel.execution.agent_prompt_rendering import render_memory_lines
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.json import JsonValue
from perdura.primitive.text_redaction import REDACTION_PLACEHOLDER, redact_exact_json
from pydantic import TypeAdapter
from pydantic_core import to_jsonable_python

_JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("inference-prompt-record"),
)


def inference_prompt_message_id(
    *,
    context_id: ContextId,
    run_id: RunId | None = None,
    inference_id: OperationId | None,
    turn: int,
    requested_at: OccurredAt,
) -> MessageId:
    """The record of one sending of one turn.

    The time is part of it: a Host that restarts an unanswered turn sends
    another request, which may say something else.
    """

    return derive_message_id(
        CommandId(
            derive_intent_digest(
                "inference.prompt",
                str(context_id),
                str(run_id),
                str(inference_id),
                str(turn),
                repr(float(requested_at)),
            )
        ),
        0,
    )


def _masked(value: object, secret_values: Mapping[str, str]) -> JsonValue:
    replacements: list[tuple[str, str]] = []
    for secret in secret_values.values():
        if secret:
            replacements.append((secret, REDACTION_PLACEHOLDER))
            # A replayed call carries its arguments as JSON text.
            escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
            if escaped != secret:
                replacements.append((escaped, REDACTION_PLACEHOLDER))
    return redact_exact_json(
        _JSON.validate_python(to_jsonable_python(value)), tuple(replacements)
    )


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    return "".join(
        str(block.get("text", "")) for block in _BLOCKS.validate_python(content)
    )


_BLOCKS = TypeAdapter(tuple[dict[str, JsonValue], ...])


def _parts(
    snapshot: AgentPromptSnapshot,
    messages: tuple[dict[str, JsonValue], ...],
    facts: InferenceFacts | None,
    sending: PromptSending | None,
    prefix: object,
    inputs: tuple[tuple[MessageId, ContextEntry], ...],
    secrets: Mapping[str, str],
) -> PromptParts | None:
    segments = snapshot.context_segments
    if segments is None:
        return None
    current = 2 + len(segments.tail)
    text = _text(messages[current]["content"])
    agent = len(str(_masked(segments.agent, secrets)))
    standing = len(str(_masked(segments.standing, secrets)))
    separator = len(SEGMENT_SEPARATOR)
    stable = len(_text(messages[1]["content"]))
    sections = {
        "system": len(_text(messages[0]["content"])) + agent + separator,
        "standing": standing + separator,
        "history": stable - agent - standing - 2 * separator,
        "tail": sum(len(_text(message["content"])) for message in messages[2:current]),
        "current": len(text),
    }
    if len(messages) > current + 1:
        sections["replay"] = sum(
            len(_text(message["content"])) for message in messages[current + 1 :]
        )

    def spans(lines: tuple[str, ...]) -> tuple[tuple[int, int], ...]:
        ranges = []
        end = len(text)
        for line in reversed(lines):
            masked = str(_masked(line, secrets))
            start = text.rfind(masked, 0, end)
            if start >= 0:
                ranges.append((start, start + len(masked)))
                end = start
        return tuple(reversed(ranges))

    # Locate each named entry in the masked request. A message left out of
    # the request has no text to show here.
    contents = tuple(_text(message["content"]) for message in messages[2 : current + 1])
    shown = []
    for identity, entry in inputs:
        masked = str(_masked(entry.text, secrets))
        for index, content in enumerate(contents, start=2):
            start = content.find(masked)
            if start >= 0:
                shown.append((identity, index, start, start + len(masked)))
                break
    return PromptParts(
        sections=tuple(sections.items()),
        input_ids=tuple(item[0] for item in shown),
        input_spans=tuple(item[1:] for item in shown),
        current_message=current,
        guides=spans(facts.guides) if facts is not None else (),
        memory_hits=spans(tuple(render_memory_lines(facts.recalled)[1:]))
        if facts is not None
        else (),
        kept_steps=() if sending is None else sending.kept_steps,
        leaving=() if sending is None else sending.leaving,
        unshown=() if sending is None else sending.unshown,
        prefix=prefix.fingerprint if isinstance(prefix, PromptCacheDirective) else None,
    )


async def record_inference_prompt(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    run_id: RunId | None = None,
    inference_id: OperationId,
    turn: int = 0,
    maintenance: bool = False,
    model_id: str,
    messages: Sequence[LLMMessage],
    sent_chars: int,
    room: PromptRoom | None,
    snapshot: AgentPromptSnapshot,
    facts: InferenceFacts | None,
    inputs: tuple[tuple[MessageId, ContextEntry], ...],
    prefix: object,
    tools: Sequence[Mapping[str, object]] = (),
    sending: PromptSending | None = None,
    inline: tuple[PromptChange, ...] = (),
    full: bool = False,
    secret_values: Mapping[str, str],
    requested_at: OccurredAt,
    deadline: LocalDeadline,
) -> None:
    """Commit what is about to be sent by the current inference."""

    if maintenance:
        purpose = InferencePromptPurpose.MAINTENANCE
    else:
        purpose = InferencePromptPurpose.REPLY
    message_id = inference_prompt_message_id(
        context_id=context_id,
        run_id=run_id,
        inference_id=inference_id,
        turn=turn,
        requested_at=requested_at,
    )
    sent = _masked(messages, secret_values)
    offered = _masked(tools, secret_values)
    await writer.submit(
        context_id,
        Command(
            command_id=CommandId(str(message_id)),
            name=RECORD_INFERENCE_PROMPT,
            data=RecordInferencePrompt(
                message_id=message_id,
                occurred_at=requested_at,
                source=_SOURCE,
                sent_chars=sent_chars,
                room=room,
                sending=sending if not turn else None,
                inline=inline,
                full=full,
                request=InferencePromptRecorded(
                    context_id=context_id,
                    run_id=run_id,
                    purpose=purpose,
                    inference_id=inference_id,
                    turn=turn,
                    model_id=model_id,
                    requested_at=requested_at,
                    revision=prompt_revision(sent, offered),
                    messages=sent,
                    parts=_parts(
                        snapshot,
                        _BLOCKS.validate_python(sent),
                        facts,
                        sending,
                        prefix,
                        inputs,
                        secret_values,
                    ),
                    tools=offered,
                ),
            ),
        ),
        deadline=deadline,
    )


__all__ = ["inference_prompt_message_id", "record_inference_prompt"]
