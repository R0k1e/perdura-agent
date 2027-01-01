"""Give each request a released Agent left open to its Context.

A released request belonged to the Run that asked. The upgrade ends a Run that
waited or was paused, but not its question: a restart of the release still
offered it, and the answer reached the Agent. Here it becomes what a request of
code is now, one of the Context, sent by the CodeRun its Step became. A call the
stop cut off waits on it no more, so the answer goes to the Agent, which may call
again. A request whose Run had ended keeps naming it, and stays closed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection

from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId
from pydantic import JsonValue, TypeAdapter

from .stored_records import released_records, rewrite_record

_MESSAGES = "context.communication_message"
_OBJECT = TypeAdapter(dict[str, JsonValue])


def give_open_requests_to_context(
    connection: sqlite3.Connection, open_runs: Collection[str]
) -> frozenset[MessageId]:
    """Rewrite each unanswered request of these Runs, and say which they are."""

    unanswered: dict[str, dict[str, JsonValue]] = {}
    for record in released_records(connection, _MESSAGES):
        fields = record.fields
        content = _OBJECT.validate_python(fields["content"])
        if content["kind"] == "interaction_response":
            unanswered.pop(str(fields["reply_to"]), None)
        elif (
            content["kind"] == "interaction_request" and content["run_id"] in open_runs
        ):
            step = _OBJECT.validate_python(fields["origin"])["step_id"]
            unanswered[record.key] = {
                **fields,
                "content": {**content, "run_id": None},
                "code_run_id": step,
            }
    for key, request in unanswered.items():
        rewrite_record(connection, _MESSAGES, key, request)
    return frozenset(MessageId(str(item["message_id"])) for item in unanswered.values())


def waiting_on_none(
    call: NativeOperationRecord, given: frozenset[MessageId]
) -> NativeOperationRecord:
    """The call without its wait, when it waited on a request the Context has now."""

    noted = call.authorization
    if noted is None or given.isdisjoint(noted.request_message_ids):
        return call
    return call.model_copy(update={"authorization": None})


__all__ = ["give_open_requests_to_context", "waiting_on_none"]
