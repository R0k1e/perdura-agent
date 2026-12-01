"""The machine session binds the durable Context across execution endings."""

from __future__ import annotations

import pytest
from perdura.cli.session_protocol import (
    SESSION_INPUT_ADAPTER,
    SessionAttachInput,
    SessionRequestId,
)
from perdura.primitive.identities import ContextId
from pydantic import ValidationError


def test_attach_addresses_one_context() -> None:
    attached = SESSION_INPUT_ADAPTER.validate_python(
        {"kind": "session.attach", "request_id": "attach", "context_id": "ctx"}
    )
    assert attached == SessionAttachInput(
        request_id=SessionRequestId("attach"), context_id=ContextId("ctx")
    )


@pytest.mark.parametrize(
    "kind", ["session.attach", "message.send", "session.finish", "session.cancel"]
)
def test_an_execution_identity_cannot_select_a_session_target(kind: str) -> None:
    payload = {
        "kind": kind,
        "request_id": "input",
        "context_id": "ctx",
        "run_id": "obsolete",
    }
    if kind == "message.send":
        payload["message"] = "follow-up"
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(payload)
