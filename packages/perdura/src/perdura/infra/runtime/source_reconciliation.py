"""Compare the source versions a call or an entry rests on with the current ones.

Pages are asked before the Context is held, because a network request must not
hold it. Files and the Runtime's own revisions are compared under the hold,
immediately before the effect commits, so nothing the Runtime does can come
between the comparison and the effect. Two windows remain, and both belong to
the source: a page may change after its server answered, and another program may
write a file after its bytes were read.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from anyio import create_task_group, to_thread
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.abi.execution.syscall import (
    STALE_SOURCE,
    StaleSourceDetails,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.source_basis import (
    SourceNotRecorded,
    current_revision,
    entry_reads,
    is_path,
    is_url,
    maintained_entries,
    reader_of,
    required_reads,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.inference_prompt import ChangedSource
from perdura.primitive.hash import sha256_hex_bytes

PAGE_CHECK_SECONDS = 10.0


class SourceUnavailable(Exception):
    """A source's current version could not be read."""


class SourceRefused(Exception):
    """A call did nothing because of a source it rests on."""

    def __init__(self, error: SyscallError) -> None:
        self.error = error
        super().__init__(error.agent_sentence)


ReadFile = Callable[[str], bytes]
ReadPage = Callable[[SourceRead], Awaitable[SourceVersion | None]]
# What each source holds now; a source that could not be read is its error.
Versions = dict[str, SourceVersion | None | SourceUnavailable]


def _file_version(read_file: ReadFile, path: str) -> SourceVersion | None:
    """The digest of a file's bytes now, or None when it no longer exists."""

    try:
        content = read_file(path)
    except FileNotFoundError:
        return None
    except (
        OSError,
        LookupError,
        ValueError,
        PermissionDeniedError,
        PermissionUnavailableError,
    ) as error:
        raise SourceUnavailable("the file cannot be read now") from error
    return SourceVersion(kind=SourceVersionKind.DIGEST, value=sha256_hex_bytes(content))


async def file_versions(read_file: ReadFile, reads: Iterable[SourceRead]) -> Versions:
    """What each file holds now, each read once and all in one worker call."""

    paths = tuple(dict.fromkeys(read.source for read in reads if is_path(read.source)))

    def answer() -> Versions:
        answers: Versions = {}
        for path in paths:
            try:
                answers[path] = _file_version(read_file, path)
            except SourceUnavailable as error:
                answers[path] = error
        return answers

    return await to_thread.run_sync(answer) if paths else {}


async def page_versions(
    read_page: ReadPage, reads: Iterable[SourceRead]
) -> dict[SourceRead, SourceVersion | None | SourceUnavailable]:
    """What each page answers now; a page that could not answer is its error."""

    answers: dict[SourceRead, SourceVersion | None | SourceUnavailable] = {}

    async def ask(read: SourceRead) -> None:
        try:
            answers[read] = await read_page(read)
        except SourceUnavailable as error:
            answers[read] = error

    async with create_task_group() as tasks:
        for read in dict.fromkeys(item for item in reads if is_url(item.source)):
            tasks.start_soon(ask, read)
    return answers


def _stale(
    reference: str, read: SourceRead, version: SourceVersion, now: SourceVersion | None
) -> SourceRefused:
    through = "" if reference == read.source else f", which {reference} rests on,"
    state = "no longer exists" if now is None else "changed since it was read"
    details = StaleSourceDetails(reference=read.source, read=version, current=now)
    return SourceRefused(
        expected_syscall_error(
            f"{read.source}{through} {state}, so nothing was done. Read it again and "
            "decide on what it says now.",
            category=SyscallErrorCategory.POLICY,
            code=STALE_SOURCE,
            summary=f"read {version}, current {now}",
            details=details.model_dump(mode="json"),
        )
    )


def _unknown(reference: str, sentence: str) -> SourceRefused:
    return SourceRefused(
        expected_syscall_error(
            sentence,
            category=SyscallErrorCategory.POLICY,
            code=SyscallErrorCode("source_unknown"),
            summary=sentence,
            details={"reference": reference},
        )
    )


@dataclass(frozen=True)
class SourceBasis:
    """The source versions one call rests on."""

    reads: tuple[tuple[str, SourceRead], ...]

    @classmethod
    def of(
        cls, state: ContextState, references: tuple[str, ...], claim: CodeRunClaim
    ) -> SourceBasis:
        try:
            return cls(
                tuple(
                    dict.fromkeys(
                        (reference, read)
                        for reference in references
                        for read in required_reads(state, reference, claim)
                    )
                )
            )
        except SourceNotRecorded as refusal:
            raise _unknown(refusal.reference, refusal.agent_sentence) from refusal

    @property
    def versions(self) -> tuple[SourceRead, ...]:
        """The versions a result built on this call carries, each once."""

        return tuple(dict.fromkeys(read for _, read in self.reads))

    async def require_pages(self, read_page: ReadPage) -> None:
        answers = await page_versions(read_page, self.versions)
        for reference, read in self.reads:
            if read in answers:
                self._require(reference, read, answers[read])

    async def require_held(self, state: ContextState, read_file: ReadFile) -> None:
        """Compare files and Runtime revisions; the caller holds the Context."""

        files = await file_versions(read_file, self.versions)
        for reference, read in self.reads:
            if not is_url(read.source):
                self._require(
                    reference,
                    read,
                    files[read.source]
                    if read.source in files
                    else current_revision(state, read.source),
                )

    @staticmethod
    def _require(
        reference: str,
        read: SourceRead,
        current: SourceVersion | None | SourceUnavailable,
    ) -> None:
        if isinstance(current, SourceUnavailable):
            raise _unknown(
                reference,
                f"{read.source} could not be checked, so nothing was done: {current}.",
            )
        if read.version is not None and current != read.version:
            raise _stale(reference, read, read.version, current)


async def changed_sources(
    state: ContextState, read_files: ReadFile, read_page: ReadPage
) -> tuple[ChangedSource, ...]:
    """The sources behind this Context's entries that are not what they read."""

    resting: dict[SourceRead, list[str]] = {}
    for entry in maintained_entries(state.context_sections):
        for read in entry_reads(state, entry):
            if read.version is not None:
                resting.setdefault(read, []).append(entry.id)
    pages = await page_versions(read_page, resting)
    files = await file_versions(read_files, resting)
    changed: list[ChangedSource] = []
    for read, entries in resting.items():
        current: SourceVersion | None | SourceUnavailable
        if is_url(read.source):
            current = pages[read]
        elif read.source in files:
            current = files[read.source]
        else:
            current = current_revision(state, read.source)
        if current == read.version:
            continue
        reader = reader_of(state, read)
        changed.append(
            ChangedSource(
                source=read.source,
                read=str(read.version),
                now=f"unknown: {current}"
                if isinstance(current, SourceUnavailable)
                else "gone"
                if current is None
                else str(current),
                entries=tuple(entries),
                read_by=None if reader is None else str(reader),
            )
        )
    return tuple(changed)


__all__ = [
    "PAGE_CHECK_SECONDS",
    "ReadFile",
    "SourceBasis",
    "SourceRefused",
    "SourceUnavailable",
    "changed_sources",
]
