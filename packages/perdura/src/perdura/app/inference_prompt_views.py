"""What the Dashboard shows of one recorded model request."""

import json

from perdura.abi.json import is_string_object_dict
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.contracts.dashboard.code_runs import (
    DashboardPromptRole,
    DashboardProviderMessageView,
    DashboardReplayedCallView,
)
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceRequestPurpose,
    DashboardInferenceRequestRef,
    DashboardInferenceRequestView,
    DashboardRequestInput,
)
from perdura.kernel.context.inference_prompt_record import InferencePromptRecorded
from perdura.kernel.context.message_entry import message_entry
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.identities import InferenceAddress
from perdura.primitive.json import JsonObject
from pydantic import TypeAdapter

_OBJECTS: TypeAdapter[tuple[JsonObject, ...]] = TypeAdapter(tuple[JsonObject, ...])


def recorded_prompt(positioned: PositionedMessage) -> InferencePromptRecorded:
    fact = positioned[2].data
    if not isinstance(fact, InferencePromptRecorded):
        raise TypeError("Expected the record of a model request")
    return fact


def request_ref(positioned: PositionedMessage) -> DashboardInferenceRequestRef:
    fact = recorded_prompt(positioned)
    return DashboardInferenceRequestRef(
        request_id=positioned[2].meta.id,
        purpose=DashboardInferenceRequestPurpose(fact.purpose.value),
        turn=fact.turn,
        model_id=fact.model_id,
        requested_at=fact.requested_at,
    )


def request_view(
    positioned: PositionedMessage,
    *,
    inference_id: InferenceAddress | None = None,
    rows: ContextRows | None = None,
) -> DashboardInferenceRequestView:
    fact = recorded_prompt(positioned)
    if inference_id is None and fact.run_id is not None:
        inference_id = InferenceAddress(str(fact.run_id))
    if inference_id is None:
        if fact.inference_id is None:
            raise ValueError("A model request has no execution identity")
        inference_id = InferenceAddress(str(fact.inference_id))
    messages = request_messages(fact)
    parts = fact.parts
    inputs = (
        ()
        if rows is None or parts is None
        else tuple(
            DashboardRequestInput(
                message_id=item.message_id, text=message_entry(rows.context, item).text
            )
            for item in rows.named(MESSAGE, parts.input_ids).values()
        )
    )
    text = ""
    if parts is not None:
        content = messages[parts.current_message].content
        if isinstance(content, str):
            text = content
        else:
            text = "".join(str(block.get("text", "")) for block in content)
    return DashboardInferenceRequestView(
        sections=None if parts is None else dict(parts.sections),
        inputs=inputs,
        guides=() if parts is None else tuple(text[a:b] for a, b in parts.guides),
        memory_hits=()
        if parts is None
        else tuple(text[a:b] for a, b in parts.memory_hits),
        media=tuple(
            block
            for message in messages
            if not isinstance(message.content, str)
            for block in message.content
            if block.get("type") == AgentContentBlockKind.MEDIA_REF
        ),
        kept_steps=() if parts is None else parts.kept_steps,
        leaving=() if parts is None else parts.leaving,
        unshown=() if parts is None else parts.unshown,
        **request_ref(positioned).model_dump(),
        context_id=fact.context_id,
        inference_id=inference_id,
        messages=messages,
        tools=_OBJECTS.validate_python(fact.tools),
    )


def request_messages(
    fact: InferencePromptRecorded,
) -> tuple[DashboardProviderMessageView, ...]:
    return tuple(
        DashboardProviderMessageView(
            role=DashboardPromptRole(str(message["role"])),
            content=content
            if isinstance(content := message["content"], str)
            else _OBJECTS.validate_python(content),
            tool_calls=tuple(
                _replayed_call(call)
                for call in _OBJECTS.validate_python(message.get("tool_calls") or ())
            ),
            tool_call_id=None
            if (call_id := message.get("tool_call_id")) is None
            else str(call_id),
        )
        for message in _OBJECTS.validate_python(fact.messages)
    )


def _replayed_call(call: JsonObject) -> DashboardReplayedCallView:
    function = call["function"]
    if not is_string_object_dict(function):
        raise ValueError("A recorded call names its function")
    text = str(function["arguments"])
    return DashboardReplayedCallView(
        call_id=str(call["id"]), name=str(function["name"]), code=_called_code(text)
    )


def _called_code(arguments: str) -> str:
    """The code a call carried; a call that carried none shows its arguments."""

    try:
        parsed: object = json.loads(arguments)
    except json.JSONDecodeError:
        return arguments
    code = parsed.get("code") if is_string_object_dict(parsed) else None
    return code if isinstance(code, str) else arguments
