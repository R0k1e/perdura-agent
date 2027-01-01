"""A call or an entry names what it rests on; what changed since is found by reading."""

from pathlib import Path

import anyio
import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.abi.execution.syscall_budget import (
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    syscall_ceiling,
)
from perdura.infra.runtime.source_questions import (
    current_instructions,
    resting_sources,
)
from perdura.infra.runtime.source_reconciliation import (
    SourceBasis,
    SourceRefused,
    changed_sources,
)
from perdura.kernel.context.code_run_state import CodeGoalRevision
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSegment,
    StoredContextEntry,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_CLAIM
from perdura.primitive.hash import sha256_hex_bytes

pytestmark = pytest.mark.anyio

_PATH = "/work/report.txt"


def _read(content: bytes) -> SourceRead:
    return SourceRead(
        source=_PATH,
        version=SourceVersion(
            kind=SourceVersionKind.DIGEST, value=sha256_hex_bytes(content)
        ),
    )


def _entry(name: str, *reads: SourceRead, kind: str = "note") -> StoredContextEntry:
    return StoredContextEntry(
        segment=ContextSegment.STANDING,
        order=int(name[-1]),
        entry=ContextEntry(id=name, kind=kind, text="A note.", reads=reads),
    )


async def _store(tmp_path: Path, *rows) -> LivedContext:
    """Code `run-a` read the file and ended; code `run-b` runs."""

    context = await open_lived_context(tmp_path / "domain.db")
    await context.ends(await context.runs("run-a"), reads=(_read(b"old"),))
    await context.runs("run-b")
    if rows:
        await context.store.step(lambda tx: tx.put(*rows))
    return context


async def _basis(context: LivedContext, *references: str) -> SourceBasis:
    def asked(rows: ContextRows) -> SourceBasis:
        (claim,) = rows.all(CODE_RUN_CLAIM)
        return SourceBasis.of(rows, references, claim)

    return await context.store.read(asked)


async def _changed(store: LivedContext, content: bytes | None):
    async def no_page(read: SourceRead) -> None:
        raise AssertionError(f"No page was read; {read=}")

    def file(path: str) -> bytes:
        assert path == _PATH
        if content is None:
            raise FileNotFoundError(path)
        return content

    return await changed_sources(await store.store.read(resting_sources), file, no_page)


async def test_a_call_is_refused_when_its_file_changed(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    basis = await _basis(store, _PATH, _PATH)
    assert basis.versions == (_read(b"old"),)
    now = await store.store.read(current_instructions)
    await basis.require_held(now, lambda path: b"old")
    with pytest.raises(SourceRefused) as refusal:
        await basis.require_held(now, lambda path: b"new")
    assert str(refusal.value) == (
        f"{_PATH} changed since it was read, so nothing was done. Read it again "
        "and decide on what it says now."
    )
    with pytest.raises(SourceRefused, match="is recorded, so it cannot be checked"):
        await _basis(store, "/work/other.txt")
    await store.close()


async def test_reading_the_sources_again_takes_nothing_from_the_time_of_a_call(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    basis = await _basis(store, _PATH)
    now = await store.store.read(current_instructions)
    seconds = 1.0
    budget = SyscallBudget(
        ceiling=SyscallCeiling.INLINE,
        remaining_seconds=100 + RESERVE_SECONDS,
        available_seconds=100,
        allowed_seconds=seconds,
    )
    with held_loop_clock() as clock:

        def slowly(path: str) -> bytes:
            clock.advance(3 * seconds)
            return b"old"

        with (
            anyio.move_on_after(seconds) as scope,
            syscall_ceiling(scope, budget, entered_at=clock()),
        ):
            await basis.require_held(now, slowly)
            assert scope.deadline - clock() == pytest.approx(seconds)
        assert not scope.cancelled_caught
    await store.close()


async def test_a_call_is_refused_when_its_instructions_changed(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path)
    now = await store.store.read(current_instructions)
    basis = await _basis(store, now.source)
    await basis.require_held(now, lambda path: b"")
    await store.store.step(lambda tx: tx.put(CodeGoalRevision(value=1)))
    changed = await store.store.read(current_instructions)
    assert changed != now
    with pytest.raises(SourceRefused, match="changed since it was read"):
        await basis.require_held(changed, lambda path: b"")
    await store.close()


async def test_maintenance_is_told_what_changed_and_who_read_it(
    tmp_path: Path,
) -> None:
    store = await _store(
        tmp_path,
        _entry("entry-1", _read(b"old")),
        _entry("entry-2", _read(b"old")),
        # Code the Runtime appended is not an entry Maintenance edits.
        _entry("entry-3", _read(b"else"), kind="code"),
    )
    assert await _changed(store, b"old") == ()
    (gone,) = await _changed(store, None)
    assert (gone.now, gone.entries, gone.read_by) == (
        "gone",
        ("entry-1", "entry-2"),
        "run-a",
    )

    # The file is read again, by code that settled: the older read keeps its own.
    await store.ends(await store.runs("run-c"), reads=(_read(b"new"),))
    (changed,) = await _changed(store, b"new")
    assert changed.source == _PATH
    assert changed.read == str(_read(b"old").version)
    assert changed.now == str(_read(b"new").version)
    assert changed.read_by == "run-a"
    await store.close()


async def test_the_reader_is_the_code_that_ended_last(tmp_path: Path) -> None:
    store = await _store(tmp_path, _entry("entry-1", _read(b"old")))
    first, second = await store.runs("run-c"), await store.runs("run-d")
    waits = await store.calls(first, "files.read", {})
    # Code that still runs has no record to page yet, whatever it read last.
    await store.returns(
        await store.calls(second, "files.read", {}), sources=(_read(b"old"),)
    )
    assert await _reader(store) == "run-a"
    await store.ends(first)
    assert await _reader(store) == "run-a"
    await store.ends(second)
    assert await _reader(store) == "run-d"
    # A call that ends after its code does not hide code that ended later.
    await store.returns(waits, sources=(_read(b"old"),))
    assert await _reader(store) == "run-d"
    await store.close()


async def test_a_reader_is_found_whatever_was_read_since(tmp_path: Path) -> None:
    """The answer costs one row, so no amount of later work can hide it."""

    store = await _store(tmp_path, _entry("entry-1", _read(b"old")))
    for number in range(3):
        await store.ends(
            await store.runs(f"later-{number}"), reads=(_read(b"%d" % number),)
        )

    class _Bounded(ContextRows):
        def page(self, kind, page):
            assert kind.name not in {"operation", "code_run_record"}
            return super().page(kind, page)

    (resting,) = (
        await store.store.log.read_rows(
            lambda rows, position: resting_sources(_Bounded(rows, position))
        )
    ).sources
    assert resting.read_by == "run-a"
    await store.close()


async def _reader(context: LivedContext) -> str | None:
    (changed,) = await _changed(context, b"new")
    return changed.read_by


async def test_entries_without_a_recorded_version_ask_nothing(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path, _entry("entry-1"))
    assert (await store.store.read(resting_sources)).sources == ()
    assert await _changed(store, b"new") == ()
    await store.close()
