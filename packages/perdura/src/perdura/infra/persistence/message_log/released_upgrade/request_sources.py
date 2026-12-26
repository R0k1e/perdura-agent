"""State on each released input which request its work goes on from."""

from __future__ import annotations

from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)

from .stored_records import StoredJson

_DEFINITIONS = {item.name: item for item in context_message_definitions()}
# How a fact that no build gives an Agent any more names what it is about.
_NAMED_BY = {
    "operation_id": RequestSourceKind.CALL,
    "run_id": RequestSourceKind.RUN,
}


def with_request_source(fields: StoredJson) -> StoredJson:
    frame = RunInboxFrame.model_validate(fields["frame"])
    source = _source(frame, str(fields["source_message_id"]))
    return {**fields, "goes_on_from": source.model_dump(mode="json")}


def _source(frame: RunInboxFrame, sent_as: str) -> RequestSource:
    name, body = frame.meta.name, frame.payload
    if name in {MESSAGE_POSTED, CONTEXT_MESSAGE_RECEIVED}:
        return RequestSource(kind=RequestSourceKind.MESSAGE, key=sent_as)
    definition = _DEFINITIONS.get(name)
    if definition is not None and issubclass(definition.payload_model(), InputFact):
        fact = definition.decode_payload(body, from_version=frame.schema_version)
        if isinstance(fact, InputFact):
            return fact.goes_on_from
    for field, kind in _NAMED_BY.items():
        if isinstance(body, dict) and isinstance(key := body.get(field), str):
            return RequestSource(kind=kind, key=key)
    return RequestSource(kind=RequestSourceKind.SHARED)


__all__ = ["with_request_source"]
