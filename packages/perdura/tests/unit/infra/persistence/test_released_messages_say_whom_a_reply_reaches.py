"""The upgrade keeps what a released Message from outside means for its reader.

A mail and an imported conversation say that a reply does not reach their
author, as a new Message says it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.histories_on_rows import open_upgraded
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_PERSISTED = Path(__file__).parents[3] / "fixtures/persisted"
_MESSAGES = _PERSISTED / "released_messages_1/mail_and_imported_history"


def _messages(rows: ContextRows) -> tuple[PostedCommunicationMessage, ...]:
    return rows.all(MESSAGE)


async def test_a_released_message_says_whom_a_reply_does_not_reach(
    tmp_path: Path,
) -> None:
    stored = json.loads((_MESSAGES / "identities.json").read_text())
    context_id = ContextId(stored["context_id"])
    upgraded = await open_upgraded(_MESSAGES / "instance", tmp_path / "copy")
    found = await upgraded.read(context_id, _messages)
    authors = {
        str(message.message_id): message.unreached_author
        for message in found
        if message.unreached_author is not None
    }
    assert set(authors) == set(stored["messages"].values())

    mail = authors[stored["messages"]["Email in INBOX, imap_uid 7; body not fetched."]]
    assert mail.name == "lin@example.test"
    assert mail.way is not None
    assert "message.reply(body=...)" in mail.way
    asked = authors[stored["messages"]["Which day suits you?"]]
    assert asked.name.startswith("Imported User of the imported conversation ")
    assert asked.way is None
    answered = authors[stored["messages"]["Let me look."]]
    assert answered.name.startswith("Imported Assistant of ")
    await upgraded.close()


async def test_a_released_message_of_anyone_else_comes_over_as_it_was(
    tmp_path: Path,
) -> None:
    source = _PERSISTED / "released_step_work_1/three_steps/instance"
    upgraded = await open_upgraded(source, tmp_path / "copy")
    found = [
        message
        for context_id in upgraded.context_ids()
        for message in await upgraded.read(context_id, _messages)
    ]
    assert found
    assert all("unreached_author" not in item.model_dump() for item in found)
    await upgraded.close()
