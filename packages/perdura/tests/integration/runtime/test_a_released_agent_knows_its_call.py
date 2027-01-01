"""An Agent of a released store still knows what it was called with.

v0.1.4 showed a called Agent its arguments and the type of the result its
creator asked for. An unfinished one still reads both after the upgrade.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_state import host_server_state
from helpers.lived_instance import LivedInstance
from helpers.queued_inference import configure_local_provider
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
)
from perdura.kernel.context.context_sections import context_entry_id
from perdura.kernel.context.rows import SECTION_ENTRY
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import LogPosition

pytestmark = pytest.mark.anyio


async def test_an_agent_still_reads_what_it_was_called_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    with DelegatedWorkInference(*["Seen."] * 20, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            await converse(host, lived.ids["asleep_id"], "Which city?")
            asked = json.dumps(inference.received_payloads)
            helpers = [
                view
                for context_id in server.services.runtime.context_ids()
                if (
                    view := await view_context(server.services.runtime, context_id)
                ).record.instructions
                == "Count the pages."
            ]
    assert "You were called with these arguments: {'city': 'Kyoto'}" in asked
    (helper,) = helpers
    (told,) = helper.sections.standing
    # v0.1.4 cut the text it kept of them long before the last file.
    assert "'chapter-00.md'" in told.text and "'chapter-39.md'" in told.text
    assert "a result of this type: int" in told.text


def _page_list(lived: LivedInstance) -> tuple[Path, Path]:
    """The store of the helper that counts pages, and the file of its arguments."""

    found = []
    for store in lived.stores()[1:]:
        with closing(sqlite3.connect(store)) as connection:
            (stored,) = released_records(connection, "context.metadata")
        called = json.loads(stored.body)
        if called["goal"] == "Count the pages.":
            value = called["goal_signature"]["arguments"]["python_value_id"]
            folder = store.parent / "python-values" / value
            found.append((store, folder / "value-graph.cloudpickle"))
    (page_list,) = found
    return page_list


def _told(store: Path) -> str:
    """The standing entry the upgrade wrote."""

    with closing(sqlite3.connect(store)) as connection:
        stored = RowReader(SQLiteRows(connection, LogPosition(0))).get(
            SECTION_ENTRY, context_entry_id("seed", "called-with")
        )
    assert stored is not None
    return stored.entry.text


async def test_arguments_that_cannot_be_read_now_are_read_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    store, file = _page_list(lived)
    file.chmod(0)
    await run_message_log_generation_upgrades(lived.root, lived.stores())
    assert lived.asked("PRAGMA user_version")[store] == 1

    file.chmod(0o600)
    await run_message_log_generation_upgrades(lived.root, lived.stores())
    assert lived.asked("PRAGMA user_version")[store] == PERSISTENCE_FORMAT_REVISION
    assert "chapter-39.md" in _told(store)


async def test_arguments_whose_file_is_gone_are_told_as_what_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    store, file = _page_list(lived)
    file.unlink()
    await run_message_log_generation_upgrades(lived.root, lived.stores())
    told = _told(store)
    assert "only this text of them is left, and it may be cut" in told
    assert "chapter-00.md" in told and "chapter-39.md" not in told
