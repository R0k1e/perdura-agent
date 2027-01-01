"""A person's title change keeps who the Context is and what it was created for."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from helpers.context_store import CONTEXT, SOURCE, open_context_store
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.context import ContextTitleSource
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.rows import context_of
from perdura.primitive.identities import MessageId, OccurredAt

_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    min_size=1,
    max_size=40,
).filter(lambda value: bool(value.strip()))
_goal_text = st.one_of(st.just(""), _text)


@settings(deadline=None)
@given(
    initial_title=_text,
    initial_goal=_goal_text,
    next_title=_text,
)
async def test_metadata_change_updates_title_and_preserves_the_creation_goal(
    initial_title: str,
    initial_goal: str,
    next_title: str,
) -> None:
    with TemporaryDirectory() as directory:
        store = await open_context_store(Path(directory) / "domain.db")
        await store.step(
            lambda tx: tx.put(
                tx.context.model_copy(
                    update={"title": initial_title, "instructions": initial_goal}
                )
            )
        )
        opened = await store.read(context_of)

        await store.run(
            CONTROL_COMMANDS,
            CHANGE_CONTEXT_METADATA,
            ChangeContextMetadata(
                context_id=CONTEXT,
                expected_revision=opened.revision,
                title=next_title,
                message_id=MessageId("metadata-changed"),
                occurred_at=OccurredAt(2.0),
                source=SOURCE,
            ),
            command_id="retitle",
        )

        assert await store.read(context_of) == opened.model_copy(
            update={
                "title": next_title.strip(),
                "title_source": ContextTitleSource.MANUAL,
                "revision": opened.revision + 1,
            }
        )
        await store.log.close()
