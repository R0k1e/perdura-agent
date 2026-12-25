"""What a mailbox item is and what its content may do are two independent facts.

The kind is a function of the Message name alone: a Channel communication
message is a message, everything else a record. The authority of a runtime
source is the content authority its producer declared, never the Requester's
or an Agent's.
"""

from __future__ import annotations

import string

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    MailboxItemKind,
    mailbox_item_kind,
)
from perdura.primitive.identities import RuntimeComponentId
from pydantic import ValidationError

_SEGMENT = st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8)
_RECORD_AUTHORITIES = st.sampled_from(
    (MessageAuthority.RUNTIME, MessageAuthority.EXTERNAL)
)
_NAMES = st.one_of(
    st.just(MESSAGE_POSTED),
    st.builds(
        lambda left, right: parse_message_name(f"{left}.{right}"), _SEGMENT, _SEGMENT
    ),
)


@given(name=_NAMES, component=_SEGMENT, authority=_RECORD_AUTHORITIES)
def test_a_runtime_source_states_the_authority_of_its_content(
    name: object, component: str, authority: MessageAuthority
) -> None:
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        component_id=RuntimeComponentId(f"actor:{component}"),
        content_authority=authority,
    )

    assert source.content_authority is authority
    expected_kind = (
        MailboxItemKind.MESSAGE if name == MESSAGE_POSTED else MailboxItemKind.RECORD
    )
    assert mailbox_item_kind(name) is expected_kind


@pytest.mark.parametrize("authority", [MessageAuthority.USER, MessageAuthority.AGENT])
def test_a_runtime_source_cannot_state_the_requester_or_an_agent(
    authority: MessageAuthority,
) -> None:
    with pytest.raises(ValidationError):
        RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            component_id=RuntimeComponentId("actor:probe"),
            content_authority=authority,
        )
