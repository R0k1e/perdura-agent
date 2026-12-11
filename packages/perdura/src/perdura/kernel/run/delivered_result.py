"""Whether a successful read returned a result its Task was already given.

A-RESULT-IS-DELIVERED-ONCE: a
Handle's result reaches the Mailbox once. A readiness, or an interaction's
answer, delivered to the Task is that delivery, so the tool result of a later
successful read of the same result is not news. ``deliverable_pending`` in
``task_inbox_projection`` is the one function that asks; this module holds the
clause it asks with.
"""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    OperationOperation,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.interaction_protocol import InteractionAnswerStatus
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.kernel.communication.messages import (
    MESSAGE_POSTED_DECODABLE_VERSIONS,
    decode_message_posted,
)
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
)
from perdura.kernel.run.inbox_models import RunInboxFrame, RunInboxState
from perdura.primitive.identities import MessageId, RunId, SchemaVersion
from pydantic import ValidationError

# The one schema version of a Plugin tool result this build decodes when it
# asks whether a read's value was already delivered.
_TOOL_RESULT_SCHEMA_VERSION = SchemaVersion(1)
_TOOL_RESULT_PREFIX = "plugin."
_TOOL_RESULT_SUFFIX = ".tool_result"
_DELIVERED_PHASES = frozenset(
    {RunInboxDeliveryPhase.RESERVED, RunInboxDeliveryPhase.CONSUMED}
)


def is_plugin_tool_result(frame: RunInboxFrame) -> bool:
    """Whether one inbox frame is a Plugin's tool result."""

    name = str(frame.meta.name)
    return name.startswith(_TOOL_RESULT_PREFIX) and name.endswith(_TOOL_RESULT_SUFFIX)


def read_was_already_delivered(
    inbox: RunInboxState,
    operations: OperationState,
    *,
    run_id: RunId,
    frame: RunInboxFrame,
) -> bool:
    """Whether this successful read returned a result its Task was already given.

    A result reaches the Mailbox once (A-RESULT-IS-DELIVERED-ONCE). A read is
    linked to the result it read by the syscall its own invocation made -- an
    ``operation.result.read`` of a Handle Operation, or an interaction read of
    a request Message -- and that result was given once the Operation's
    readiness, or the request's answer, was reserved for or consumed by a Step
    of this Task. A read that raised is never stale by this clause: its row
    states the Step's own raise.
    """

    if frame.schema_version != _TOOL_RESULT_SCHEMA_VERSION:
        return False
    try:
        payload = PluginToolResultPayload.model_validate(frame.payload)
    except ValidationError:
        # A frame this build cannot decode stays deliverable: withholding a
        # delivery is never the answer to a shape question (task_inbox_projection).
        return False
    if payload.error is not None:
        return False
    read_call = operations.get(payload.operation_id)
    if read_call is None or read_call.request.invocation_key is None:
        return False
    for record in operations.invoked_by(run_id, read_call.request.invocation_key):
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            continue
        name = str(record.request.name)
        if name == OperationOperation.RESULT_READ.value:
            read_operation_id = arguments.get("operation_id")
            if isinstance(read_operation_id, str) and _readiness_was_delivered(
                inbox, run_id, read_operation_id
            ):
                return True
        if name == InteractionOperation.GET.value:
            request_message_id = arguments.get("request_message_id")
            if isinstance(request_message_id, str) and _answer_was_delivered(
                inbox, run_id, MessageId(request_message_id)
            ):
                return True
    return False


def interaction_answer_was_read(
    read_answers: frozenset[tuple[MessageId, MessageId]],
    *,
    frame: RunInboxFrame,
) -> bool:
    """Whether this Run already read this exact interaction answer via its Handle.

    The reply Message and ``InteractionRequestHandle.get()`` are two delivery
    paths for one result. If a successful GET returned this response while the
    Step was still running, the pending reply is no longer new work that should
    wake another Step. Matching the exact request and response identities keeps
    an unrelated GET, a pending read, or a different response deliverable.
    """

    if (
        frame.meta.name != MESSAGE_POSTED
        or frame.schema_version not in MESSAGE_POSTED_DECODABLE_VERSIONS
        or frame.meta.reply_to is None
        or (frame.meta.reply_to, frame.meta.id) not in read_answers
    ):
        return False
    try:
        posted = decode_message_posted(
            frame.payload, schema_version=frame.schema_version
        )
    except ValidationError:
        return False
    return isinstance(posted.content, InteractionResponseContent)


def interaction_answer_reads(
    operations: OperationState,
    *,
    run_id: RunId,
) -> frozenset[tuple[MessageId, MessageId]]:
    """Index exact interaction replies successfully read by this Run's Handle."""

    reads: set[tuple[MessageId, MessageId]] = set()
    for record in operations.of_run(run_id):
        if (
            str(record.request.name) != InteractionOperation.GET.value
            or record.outcome is not OperationOutcome.SUCCEEDED
            or record.result is None
            or not isinstance(record.request.arguments, dict)
        ):
            continue
        request_message_id = record.request.arguments.get("request_message_id")
        result = record.result.value
        if (
            isinstance(request_message_id, str)
            and isinstance(result, dict)
            and result.get("status") in set(InteractionAnswerStatus)
            and isinstance(result.get("message_id"), str)
        ):
            reads.add((MessageId(request_message_id), MessageId(result["message_id"])))
    return frozenset(reads)


def _given(inbox: RunInboxState, run_id: RunId, message_id: MessageId) -> bool:
    position = inbox.delivery_position(run_id, message_id)
    return (
        position is not None and inbox.deliveries[position].phase in _DELIVERED_PHASES
    )


def _readiness_was_delivered(
    inbox: RunInboxState, run_id: RunId, operation_id: str
) -> bool:
    return any(
        frame.meta.name == HANDLE_READY
        and frame.schema_version in HANDLE_READY_DECODABLE_VERSIONS
        and str(
            decode_handle_ready(
                frame.payload, schema_version=frame.schema_version
            ).operation_id
        )
        == operation_id
        and _given(inbox, run_id, frame.message_id)
        for frame in inbox.frames_naming_operation(operation_id)
    )


def _answer_was_delivered(
    inbox: RunInboxState, run_id: RunId, request_message_id: MessageId
) -> bool:
    for frame in inbox.frames_replying_to(request_message_id):
        if (
            frame.meta.name != MESSAGE_POSTED
            or frame.schema_version not in MESSAGE_POSTED_DECODABLE_VERSIONS
        ):
            continue
        posted = decode_message_posted(
            frame.payload, schema_version=frame.schema_version
        )
        if isinstance(posted.content, InteractionResponseContent) and _given(
            inbox, run_id, frame.message_id
        ):
            return True
    return False


__all__ = [
    "interaction_answer_reads",
    "interaction_answer_was_read",
    "is_plugin_tool_result",
    "read_was_already_delivered",
]
