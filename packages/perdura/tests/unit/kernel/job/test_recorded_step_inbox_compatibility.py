"""Historical Step inbox records still decode through the retained models."""

from __future__ import annotations

import pytest
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)

_MESSAGE_NAME = parse_message_name("test.directive_mailbox")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:recorded"),
)


def test_run_inbox_frame_rejects_a_foreign_message_identity() -> None:
    meta = MessageMeta(
        id=MessageId("canonical"),
        name=_MESSAGE_NAME,
        source=_SOURCE,
        at=OccurredAt(1.0),
    )
    with pytest.raises(ValueError, match="Message identity mismatch"):
        RunInboxFrame(
            message_id=MessageId("expected"),
            schema_version=SchemaVersion(1),
            meta=meta,
            payload={"text": "expected"},
        )
