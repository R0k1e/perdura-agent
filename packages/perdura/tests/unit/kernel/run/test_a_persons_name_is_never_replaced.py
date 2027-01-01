"""An automatic title names an untitled Context once; a person can rename it."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from perdura.abi.context import ContextTitleSource
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.rows import context_of
from perdura.primitive.identities import MessageId, OccurredAt


async def _retitled(
    store: ContextStore, title: str, source: ContextTitleSource, key: str
) -> tuple[str, ...]:
    context = await store.read(context_of)
    committed = await store.run(
        CONTROL_COMMANDS,
        CHANGE_CONTEXT_METADATA,
        ChangeContextMetadata(
            context_id=CONTEXT,
            expected_revision=context.revision,
            title=title,
            title_source=source,
            message_id=MessageId(key),
            occurred_at=OccurredAt(1.0),
            source=SOURCE,
        ),
        command_id=key,
    )
    assert committed.transaction is not None
    return tuple(str(fact.meta.name) for fact in committed.transaction.facts)


async def test_an_automatic_title_lands_only_on_an_untitled_context(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    names = await _retitled(store, "Automatic", ContextTitleSource.AUTO, "auto")

    titled = await store.read(context_of)
    assert (titled.title, titled.title_source) == (
        "Automatic",
        ContextTitleSource.AUTO,
    )
    assert str(CONTEXT_CHANGED) not in names
    with pytest.raises(ContextCommandRefused):
        await _retitled(store, "Again", ContextTitleSource.AUTO, "again")
    await _retitled(store, "Mine", ContextTitleSource.MANUAL, "manual")
    renamed = await store.read(context_of)
    assert (renamed.title, renamed.title_source) == (
        "Mine",
        ContextTitleSource.MANUAL,
    )
    await store.log.close()
