"""Record each request to a model before it is sent."""

import json
from collections.abc import Mapping, Sequence

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import LLMMessage
from perdura.app.code_run_submission import CodeSubmissionWriter
from perdura.kernel.context.context_sections import (
    PromptChange,
    PromptRoom,
    PromptSending,
)
from perdura.kernel.context.inference_prompt_record import (
    RECORD_INFERENCE_PROMPT,
    InferencePromptPurpose,
    InferencePromptRecorded,
    RecordInferencePrompt,
    prompt_revision,
)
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
                sending=sending,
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
                    tools=offered,
                ),
            ),
        ),
        deadline=deadline,
    )


__all__ = ["inference_prompt_message_id", "record_inference_prompt"]
