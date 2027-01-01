"""A long list is read page by page, each row once, whatever is left out."""

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.inbox_entries import inbox_entry
from perdura.kernel.context.reads import newest_page
from perdura.kernel.context.rows import INPUT
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId


def _walk(rows: RowReader, *, limit: int, step: int) -> list[str]:
    seen: list[str] = []
    before: int | None = None
    while True:
        page = newest_page(
            rows,
            INPUT,
            limit=limit,
            before=before,
            keep=None if step == 1 else lambda row: int(row.message_id) % step == 0,
        )
        assert len(page.rows) <= limit
        seen.extend(str(row.message_id) for row in page.rows)
        if page.before is None:
            return seen
        before = page.before


@pytest.mark.parametrize("count", [0, 1, 5, 6, 40])
@pytest.mark.parametrize("step", [1, 7, 100])
async def test_pages_hold_every_kept_row_once(tmp_path, count: int, step: int) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        *(
            inbox_entry(MessageId(str(number)), source_context_id=CONTEXT)
            for number in range(1, count + 1)
        ),
    )

    for limit in (1, 5):
        assert await store.read(
            lambda rows, limit=limit: _walk(rows, limit=limit, step=step)
        ) == [str(number) for number in range(count, 0, -1) if number % step == 0]
    await store.log.close()


async def test_a_page_older_than_every_row_is_empty(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        inbox_entry(MessageId("one"), source_context_id=CONTEXT),
    )
    page = await store.read(lambda rows: newest_page(rows, INPUT, limit=5, before=1))
    assert (page.rows, page.before) == ((), None)
    await store.log.close()
