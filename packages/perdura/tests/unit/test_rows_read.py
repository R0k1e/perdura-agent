"""The helper that says which rows of a store were read."""

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from helpers.rows_read import record_rows_read
from perdura.kernel.context.rows import INFERENCE, MESSAGE

pytestmark = pytest.mark.anyio


async def test_a_row_counts_once_and_only_for_its_own_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, other = tmp_path / "asked.db", tmp_path / "other.db"
    context = await open_lived_context(asked)
    quiet = await open_lived_context(other)
    first = await context.hears("First")
    for index in range(4):
        await context.hears(f"Later {index}")
    stored = len(await context.read(lambda rows: rows.all(MESSAGE)))

    seen = record_rows_read(monkeypatch)
    for _ in range(2):
        assert await context.read(lambda rows: rows.get(MESSAGE, first)) is not None
    assert seen.of(asked, MESSAGE) == 1
    assert seen.of(asked, INFERENCE) == 0
    assert seen.of(other, MESSAGE) == 0
    seen.take(asked)
    assert len(await context.read(lambda rows: rows.named(MESSAGE, [first]))) == 1
    assert seen.take(asked) == {MESSAGE.name: 1}
    await context.read(lambda rows: rows.stored_by_kind(MESSAGE))
    assert seen.take(asked) == {MESSAGE.name: stored}

    await context.read(lambda rows: rows.all(MESSAGE))
    assert seen.of(asked, MESSAGE) == stored
    await context.close()
    await quiet.close()
