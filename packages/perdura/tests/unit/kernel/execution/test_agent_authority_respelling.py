"""The closed message-authority set names `agent`, never `agent_self`."""

from __future__ import annotations

from perdura.abi.notice.message import MessageAuthority


def test_the_closed_authority_set_has_no_agent_self() -> None:
    assert {member.value for member in MessageAuthority} == {
        "user",
        "external",
        "runtime",
        "agent",
    }
