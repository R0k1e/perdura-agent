"""Exact native CodeRun records used by explicit Context history and search."""

from perdura.abi.json import JsonObject
from perdura.app.context_execution_port import ContextExecutionMessages
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunSettlement
from perdura.primitive.identities import ContextId, MessageId


async def read_code_run_submission(
    messages: ContextExecutionMessages,
    context_id: ContextId,
    code_run_id: CodeRunId,
    submission_id: MessageId,
) -> CodeRunSubmitted:
    submitted = await messages.get_message(context_id, submission_id)
    source = None if submitted is None else submitted[2].data
    if (
        not isinstance(source, CodeRunSubmitted)
        or source.context_id != context_id
        or source.code_run_id != code_run_id
    ):
        raise LookupError("Execution history is missing its exact CodeRun source")
    return source


def code_run_history_item(
    source: CodeRunSubmitted,
    outcome: CodeRunSettlement,
    submission_id: MessageId,
    terminal_id: MessageId,
) -> JsonObject:
    return {
        "code_run_id": source.code_run_id,
        "source_message_id": submission_id,
        "terminal_message_id": terminal_id,
        "code": source.canonical_code,
        "result": outcome.value_excerpt,
        "error": outcome.detail or None,
        "status": outcome.outcome.value,
    }
