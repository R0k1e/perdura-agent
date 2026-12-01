"""Single-root memory store for the LLM-Wiki runtime.

The store holds one root rather than a set of named bundles. A concept's identity is its
path inside that one root, ending in `.md`. `perdura.abi.plugin.memory_path` admits a
wiki path argument; this store is handed a name and never derives one. The store is
writable, so neither a read path nor a write path carries a per-directory authorization
branch.

One document may not deny the store: a document that cannot be parsed is
skipped and recorded as a diagnostic carrying its path and the reason, leaving
every other document searchable and readable. A read of an unreadable file
raises with that reason. Each directory's `index.md` is a file the Agent
writes; `upsert` keeps the row of the document it writes and fills a missing
directory pointer on each ancestor index. No `log.md` is ever written, and one
authored elsewhere is never read as a concept and never touched.
"""

import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol, runtime_checkable

import yaml
from anyio import to_thread
from loguru import logger
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.memory_path import INDEX_FILE_NAME, document_name
from perdura.abi.plugin.memory_provider import MemoryFilesystemPort
from perdura.abi.plugin.memory_records import (
    MEMORY_SEARCH_EXCERPT_CHARS,
    FrozenMemoryValue,
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.abi.tool.results import KernelError
from perdura.plugins.builtin.llm_wiki.format import (
    directory_of,
    first_list_item_destination,
    index_name_for,
    index_row,
    parse_document,
    resolve_store_link,
    serialize_document,
)
from perdura.plugins.builtin.llm_wiki.models import WikiFieldWeights
from perdura.plugins.builtin.llm_wiki.runtime_settings import read_wiki_field_weights
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import ContextId
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    fold_text,
    whole_at,
)
from pydantic import BaseModel, ConfigDict

OKF_VERSION = "0.2"
"""The format version a created root `index.md` declares (OKF §8, §12)."""

INDEX_DIRECTORY_ROW_LIMIT = 64
"""Counted list-item rows a directory index may hold; a write that would add
one more is refused wholly."""

RESERVED_FILE_NAMES = frozenset({"index.md", "log.md"})
"""Filenames that are never a concept and never a write target (OKF §3.1)."""

_SHIPPED_FIELD_WEIGHTS = WikiFieldWeights()
_MARKDOWN_SUFFIX = ".md"
_NEW_DOCUMENT_MODE = 0o644
_UNREADABLE_DOCUMENT_FAILURES = (OSError, ValueError, yaml.YAMLError)
_OBSERVED_HEADING = "# observed"
_COARSE_CLOCK_TICK_NS = 2_000_000_000
"""A clock that writes whole-second mtimes may tick only every two seconds."""
_FINE_CLOCK_TICK_NS = 50_000_000
"""A sub-second mtime clock ticks at least this often, even a coarse kernel one."""


class MemoryIndexDirectoryRowLimit(KernelError, ValueError):
    """A write would add a counted index row past `INDEX_DIRECTORY_ROW_LIMIT`.

    Expected: the Agent is told the directory, the current count, and the
    limit, and nothing was written.
    """

    def __init__(self, *, directory: str, count: int, limit: int) -> None:
        self.directory = directory
        self.count = count
        self.limit = limit
        super().__init__(
            "llm_wiki/store.py: wiki.write would add a row past the directory "
            "index limit; nothing was written; "
            f"directory={directory!r} count={count} limit={limit}"
        )

    @property
    def agent_sentence(self) -> str:
        location = f"{self.directory}/" if self.directory else "the store root"
        return (
            f"{location} already lists {self.count} entries; "
            f"the limit is {self.limit}; nothing was written."
        )


class UnreadableMemoryDocument(Exception):
    """A markdown file under the store could not be parsed as a document."""

    def __init__(self, *, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(
            "llm_wiki/store.py: the document cannot be read; "
            f"path={path!r} reason={reason!r}"
        )


class MemoryDiagnostic(BaseModel):
    """One document the store walk could not parse.

    Observable and never fatal: the store keeps every other document indexed,
    searchable and readable.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    reason: str


@dataclass
class _MemoryIndex:
    """The store's live index. Every field is guarded by the store's lock."""

    root: Path
    documents: dict[str, MemoryRecord] = field(default_factory=dict)
    diagnostics: dict[str, str] = field(default_factory=dict)
    # What each indexed document looked like on disk when it was last read.
    # A document is reindexed when, and only when, this stops matching, so a
    # read costs one `stat` per file and a parse only for what moved.
    fingerprints: dict[str, tuple[int, int, int, int, int]] = field(
        default_factory=dict
    )
    # Directory identities and change stamps from the last membership walk.
    # ctime also detects a membership change whose mtime was restored.
    present: dict[str, Path] = field(default_factory=dict)
    directories: dict[Path, tuple[int, int, int, int, int]] = field(
        default_factory=dict
    )
    directories_trusted: bool = False
    # Every index.md under the root, keyed by its store-relative name, and
    # the fingerprint of each, so a hand edit is seen on the next read.
    indexes: dict[str, str] = field(default_factory=dict)
    index_fingerprints: dict[str, tuple[int, int, int, int, int]] = field(
        default_factory=dict
    )
    index_files: dict[str, Path] = field(default_factory=dict)
    # Counts every change to documents, diagnostics or indexes; the snapshot
    # is cached against it.
    version: int = 0
    snapshot: tuple[int, MemoryContextSnapshot] | None = None


@runtime_checkable
class QuerySegmentation(Protocol):
    def segment_query_terms(self, query: str) -> tuple[str, ...]: ...


QUERY_SEGMENTATION = PluginImplementationReference(
    plugin=plugin_name("llm-wiki"),
    module="perdura.plugins.builtin.llm_wiki.query_segmentation",
    interface=QuerySegmentation,
)


@dataclass
class _MemoryStoreState:
    index: _MemoryIndex | None = None
    mutated_index_names: tuple[str, ...] = ()


class LLMWikiStore:
    """Memory runtime over one OKF store."""

    injection_rule_text = (
        "Reaches the Agent as a Context Memory Index section of the Data "
        "Plane for each explicitly authorized Context store. Each is its root "
        "index.md as the file is, followed by what the indexes miss, "
        "computed once per Step assembly; the text injected for a given "
        "Step is recorded on that Step."
    )

    def __init__(
        self,
        root: Path | None = None,
        *,
        implementations: PluginImplementationResolver,
        context_id: ContextId | None = None,
        field_weights: WikiFieldWeights = _SHIPPED_FIELD_WEIGHTS,
    ) -> None:
        self._root = root
        self._implementations = implementations
        self._context_id = context_id
        self._field_weights = field_weights
        self._state = _MemoryStoreState()
        self._filesystem: MemoryFilesystemPort | None = None
        # A store may be read from more than one thread, so every index
        # mutation and every read of it happens under this lock.
        self._index_lock = threading.RLock()

    @property
    def _index(self) -> _MemoryIndex | None:
        return self._state.index

    @_index.setter
    def _index(self, value: _MemoryIndex | None) -> None:
        self._state.index = value

    @property
    def _mutated_index_names(self) -> tuple[str, ...]:
        return self._state.mutated_index_names

    @_mutated_index_names.setter
    def _mutated_index_names(self, value: tuple[str, ...]) -> None:
        self._state.mutated_index_names = value

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> "LLMWikiStore":
        clone = LLMWikiStore(
            self._root,
            implementations=self._implementations,
            context_id=self._context_id,
            field_weights=self._field_weights,
        )
        clone._state = self._state
        clone._index_lock = self._index_lock
        clone._filesystem = filesystem
        return clone

    def _require_filesystem(self) -> MemoryFilesystemPort:
        if self._filesystem is None:
            raise PermissionError(
                "Memory I/O requires its operation filesystem capability"
            )
        return self._filesystem

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> "LLMWikiStore":
        return LLMWikiStore(
            root,
            implementations=self._implementations,
            context_id=context_id,
            field_weights=self._field_weights,
        )

    def with_plugin_configuration(
        self,
        values: Mapping[str, object],
    ) -> "LLMWikiStore":
        """Return this store ranking by its own committed configuration."""

        return LLMWikiStore(
            self._root,
            implementations=self._implementations,
            context_id=self._context_id,
            field_weights=read_wiki_field_weights(values),
        )

    @property
    def name(self) -> str:
        return "llm-wiki"

    @property
    def injection_rule(self) -> str:
        return self.injection_rule_text

    @property
    def root(self) -> Path:
        return self._require_root()

    def is_available(self) -> bool:
        return self._root is not None

    async def initialize(self) -> None:
        with self._index_lock:
            self._require_index()

    async def shutdown(self) -> None:
        with self._index_lock:
            self._index = None

    def mutated_index_names(self) -> tuple[str, ...]:
        """Store-relative `index.md` names the last `upsert` created or changed.

        Own-row replace counts as a change. An ancestor index whose pointer
        already existed is omitted, so a this-Task grant does not cover a
        file this write did not mutate.
        """

        with self._index_lock:
            return self._mutated_index_names

    async def upsert(self, record: MemoryRecord) -> str:
        stored_path = document_name(record.path)
        stored = (
            record
            if record.path == stored_path
            else record.model_copy(update={"path": stored_path})
        )
        relative_path = self._require_write_target(stored.path)
        root = self._require_root()
        file_path = root / relative_path
        with self._index_lock:
            filesystem = self._require_filesystem()
            write_paths = {file_path, root / index_name_for(stored.path)}
            for _child, parent, _segment in _ancestor_fill_pairs(stored.path):
                write_paths.add(
                    root
                    / (f"{parent}/{INDEX_FILE_NAME}" if parent else INDEX_FILE_NAME)
                )
            filesystem.prepare_write_paths(tuple(sorted(write_paths)))
            index = self._require_index()
            planned = _plan_write_indexes(
                root,
                filesystem=filesystem,
                document_name=stored.path,
                title=stored.title,
                description=stored.description,
            )
            filesystem.ensure_directory(file_path.parent)
            filesystem.replace_text(file_path, serialize_document(stored))
            mutated: list[str] = []
            for mutation in planned:
                filesystem.ensure_directory(mutation.path.parent)
                filesystem.replace_text(mutation.path, mutation.text)
                mutated.append(mutation.name)
                _read_one_index(index, mutation.name, mutation.path, filesystem)
            self._mutated_index_names = tuple(mutated)
            _index_one_document(
                index,
                document_path=stored.path,
                file_path=file_path,
                filesystem=filesystem,
            )
            _remember_fingerprint(
                index,
                document_path=stored.path,
                file_path=file_path,
                filesystem=filesystem,
            )
            index.present[stored.path] = file_path
            index.version += 1
        return stored.path

    async def get(self, path: str) -> MemoryRecord:
        document_path = document_name(path)
        with self._index_lock:
            index = self._read_index()
            if PurePosixPath(document_path).name == INDEX_FILE_NAME:
                text = index.indexes.get(document_path)
                if text is None:
                    raise LookupError(
                        "llm_wiki/store.py:LLMWikiStore.get: index does not "
                        f"exist; path={document_path!r} "
                        f"file={(self._require_root() / document_path).as_posix()!r}"
                    )
                return MemoryRecord(
                    path=document_path,
                    type="index",
                    title="",
                    content=text,
                )
            record = index.documents.get(document_path)
            reason = index.diagnostics.get(document_path)
        if reason is not None:
            raise UnreadableMemoryDocument(path=document_path, reason=reason)
        if record is None:
            root = self._require_root()
            raise LookupError(
                "llm_wiki/store.py:LLMWikiStore.get: concept does not exist; "
                f"path={document_path!r} "
                f"file={(root / document_path).as_posix()!r}"
            )
        return record

    async def delete(self, path: str) -> bool:
        relative_path = self._require_write_target(path)
        document_path = document_name(relative_path.as_posix())
        root = self._require_root()
        file_path = root / relative_path
        if not self._require_filesystem().unlink(file_path):
            return False
        with self._index_lock:
            index = self._require_index()
            index.documents.pop(document_path, None)
            index.diagnostics.pop(document_path, None)
            index.fingerprints.pop(document_path, None)
            index.present.pop(document_path, None)
            index.version += 1
        return True

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        """Rank the store against the query's terms, strongest first.

        A concept matching no term is absent rather than present with score
        zero, and an empty query yields nothing at all.
        """

        records = self.indexed_records()
        if not records:
            return []
        terms = await to_thread.run_sync(self._segment_query_terms, query)
        if not terms:
            return []
        scored = [
            (record, _record_score(record, terms, self._field_weights))
            for record in records
            if _passes_filters(record, filters)
        ]
        matched = [(record, score) for record, score in scored if score > 0.0]
        matched.sort(key=lambda item: (-item[1], item[0].path))
        return [
            MemorySearchHit(
                record=record,
                score=score,
                matched_lines=_matched_body_lines(record.content, terms),
            )
            for record, score in matched[offset : offset + limit]
        ]

    def _segment_query_terms(self, query: str) -> tuple[str, ...]:
        return self._implementations.resolve(QUERY_SEGMENTATION).segment_query_terms(
            query
        )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        with self._index_lock:
            index = self._read_index()
            if index.snapshot is not None and index.snapshot[0] == index.version:
                return index.snapshot[1]
            root_index = index.indexes.get(INDEX_FILE_NAME, "")
            facts = _index_facts(index)
            blocks: list[str] = []
            if root_index:
                blocks.append(root_index.rstrip("\n"))
            if facts:
                blocks.append(_OBSERVED_HEADING + "\n" + "\n".join(facts))
            prompt = "\n\n".join(blocks)
            display = fold_text(
                prompt,
                limit=OBSERVATION_TEXT_CHAR_LIMIT,
                keep=Keep.BOTH,
                where=whole_at(INDEX_FILE_NAME),
            )
            metadata: dict[str, FrozenMemoryValue] = {"plugin": "llm-wiki"}
            if display.omitted_characters == 0 and root_index:
                metadata["root_index_shown_whole"] = True
                metadata["root_index_sha256"] = sha256_hex(root_index)
            else:
                metadata["root_index_shown_whole"] = False
            snapshot = MemoryContextSnapshot(
                prompt_text=display.text,
                metadata=metadata,
            )
            index.snapshot = (index.version, snapshot)
        return snapshot

    def shown_root_index_grant(self) -> tuple[str, str] | None:
        """The root index.md path and hash when the last snapshot showed it whole.

        A cut display is not the file, so it seeds no grant. The hash is the
        file's, not the section that appends facts.
        """

        with self._index_lock:
            index = self._index
            if index is None:
                return None
            root_index = index.indexes.get(INDEX_FILE_NAME, "")
            if not root_index:
                return None
            facts = _index_facts(index)
            blocks: list[str] = [root_index.rstrip("\n")]
            if facts:
                blocks.append(_OBSERVED_HEADING + "\n" + "\n".join(facts))
            display = fold_text(
                "\n\n".join(blocks),
                limit=OBSERVATION_TEXT_CHAR_LIMIT,
                keep=Keep.BOTH,
                where=whole_at(INDEX_FILE_NAME),
            )
            if display.omitted_characters != 0:
                return None
            return (
                str(self._require_root() / INDEX_FILE_NAME),
                sha256_hex(root_index),
            )

    def indexed_records(self) -> list[MemoryRecord]:
        """Every indexed concept, ordered by path."""

        with self._index_lock:
            return [
                record for _path, record in sorted(self._read_index().documents.items())
            ]

    def diagnostics(self) -> tuple[MemoryDiagnostic, ...]:
        """Every document currently skipped, with the reason it was skipped."""

        with self._index_lock:
            return tuple(
                MemoryDiagnostic(path=document_path, reason=reason)
                for document_path, reason in sorted(
                    self._read_index().diagnostics.items()
                )
            )

    def _require_write_target(self, path: str) -> Path:
        normalized_path = document_name(path)
        last_segment = normalized_path.rsplit("/", 1)[-1]
        if last_segment in RESERVED_FILE_NAMES:
            raise OperationRefused(
                "memory: that file name is reserved for the wiki itself, so it "
                "cannot hold a concept; choose another name.",
                details={
                    "path": path,
                    "segment": last_segment,
                    "reserved": sorted(RESERVED_FILE_NAMES),
                },
            )
        return Path(normalized_path)

    def _require_root(self) -> Path:
        root = self._root
        if root is None:
            raise OperationRefused(
                "memory: this runtime holds no memory root, so memory is not available."
            )
        return root

    def _read_index(self) -> _MemoryIndex:
        """The index, brought level with the store before it is read.

        A write made outside this store -- an Agent's own file write, an
        editor, a mount -- is observed here rather than through a filesystem
        subscription. Entered only from a read, so a store nobody reads does no
        work at all; this is cache invalidation on the read path, not a poll.
        """

        with self._index_lock:
            index = self._require_index()
            if _revalidate(index, self._require_filesystem()):
                index.version += 1
            return index

    def _require_index(self) -> _MemoryIndex:
        with self._index_lock:
            index = self._index
            if index is not None:
                return index
            loaded = _load_memory_index(
                self._require_root(), self._require_filesystem()
            )
            self._index = loaded
            return loaded


def tag_matches_filter(tag: str, filter_tag: str) -> bool:
    """Whether one concept tag answers a filter naming a tag subtree.

    Equality alone would make the hierarchy decorative; a bare prefix match
    without the slash would let `projectX` answer for `project`.
    """

    folded_tag = tag.casefold()
    folded_filter = filter_tag.casefold()
    if folded_tag == folded_filter:
        return True
    return folded_tag.startswith(f"{folded_filter}/")


@dataclass(frozen=True)
class _IndexMutation:
    """One `index.md` this write will create or rewrite."""

    name: str
    path: Path
    text: str


def _counted_index_rows(text: str, *, from_directory: str) -> int:
    """List-item rows whose first destination is a document or directory."""

    count = 0
    for line in text.splitlines():
        destination = first_list_item_destination(line)
        if destination is None:
            continue
        try:
            resolve_store_link(destination, from_directory=from_directory)
        except ValueError:
            continue
        count += 1
    return count


def _require_room_for_one_more(*, directory: str, text: str | None) -> None:
    count = 0 if text is None else _counted_index_rows(text, from_directory=directory)
    if count >= INDEX_DIRECTORY_ROW_LIMIT:
        raise MemoryIndexDirectoryRowLimit(
            directory=directory, count=count, limit=INDEX_DIRECTORY_ROW_LIMIT
        )


def _line_resolves_to(line: str, *, from_directory: str, resolved_name: str) -> bool:
    destination = first_list_item_destination(line.rstrip("\n"))
    if destination is None:
        return False
    try:
        resolved = resolve_store_link(destination, from_directory=from_directory)
    except ValueError:
        return False
    return resolved == resolved_name


def _created_index_text(*, directory: str, row: str) -> str:
    if directory:
        return f"{row}\n"
    return f"---\nokf_version: {OKF_VERSION!r}\n---\n\n{row}\n"


def _keep_document_row_text(
    existing: str | None,
    *,
    document_name: str,
    title: str,
    description: str,
) -> str:
    """The own-directory index text after this document's row is kept."""

    name = document_name
    target = PurePosixPath(name).name
    row = index_row(title=title, target=target, description=description)
    directory = directory_of(name)
    if existing is None:
        _require_room_for_one_more(directory=directory, text=None)
        return _created_index_text(directory=directory, row=row)
    lines = existing.splitlines(keepends=True)
    replaced = False
    for position, line in enumerate(lines):
        if not _line_resolves_to(line, from_directory=directory, resolved_name=name):
            continue
        newline = "\n" if line.endswith("\n") else ""
        lines[position] = f"{row}{newline}"
        replaced = True
        break
    if replaced:
        text = "".join(lines)
        if not text.endswith("\n"):
            text = f"{text}\n"
        return text
    _require_room_for_one_more(directory=directory, text=existing)
    body = existing if existing.endswith("\n") else f"{existing}\n"
    return f"{body}{row}\n"


def _directory_pointer_row(segment: str) -> str:
    return index_row(title=segment, target=f"{segment}/", description="")


def _ancestor_fill_pairs(document_name: str) -> tuple[tuple[str, str, str], ...]:
    """`(child_directory, parent_directory, segment)` from nearest to root."""

    directory = directory_of(document_name)
    pairs: list[tuple[str, str, str]] = []
    while directory:
        parent = directory_of(directory)
        segment = PurePosixPath(directory).name
        pairs.append((directory, parent, segment))
        directory = parent
    return tuple(pairs)


def _index_text_on_disk(path: Path, filesystem: MemoryFilesystemPort) -> str | None:
    try:
        return filesystem.read_text(path)
    except FileNotFoundError:
        return None


def _plan_write_indexes(
    root: Path,
    *,
    filesystem: MemoryFilesystemPort,
    document_name: str,
    title: str,
    description: str,
) -> tuple[_IndexMutation, ...]:
    """Own-row keep plus missing ancestor pointers, refused before any write."""

    planned: list[_IndexMutation] = []
    own_name = index_name_for(document_name)
    own_path = root / own_name
    planned.append(
        _IndexMutation(
            name=own_name,
            path=own_path,
            text=_keep_document_row_text(
                _index_text_on_disk(own_path, filesystem),
                document_name=document_name,
                title=title,
                description=description,
            ),
        )
    )
    for child_directory, parent_directory, segment in _ancestor_fill_pairs(
        document_name
    ):
        parent_name = (
            INDEX_FILE_NAME
            if not parent_directory
            else f"{parent_directory}/{INDEX_FILE_NAME}"
        )
        parent_path = root / parent_name
        child_index = f"{child_directory}/{INDEX_FILE_NAME}"
        existing = _index_text_on_disk(parent_path, filesystem)
        if existing is not None:
            already = any(
                _line_resolves_to(
                    line,
                    from_directory=parent_directory,
                    resolved_name=child_index,
                )
                for line in existing.splitlines()
            )
            if already:
                continue
        row = _directory_pointer_row(segment)
        if existing is None:
            _require_room_for_one_more(directory=parent_directory, text=None)
            text = _created_index_text(directory=parent_directory, row=row)
        else:
            _require_room_for_one_more(directory=parent_directory, text=existing)
            body = existing if existing.endswith("\n") else f"{existing}\n"
            text = f"{body}{row}\n"
        planned.append(_IndexMutation(name=parent_name, path=parent_path, text=text))
    return tuple(planned)


def _read_one_index(
    index: _MemoryIndex, name: str, file_path: Path, filesystem: MemoryFilesystemPort
) -> None:
    fingerprint = _fingerprint(file_path, filesystem)
    if fingerprint is None:
        index.indexes.pop(name, None)
        index.index_fingerprints.pop(name, None)
        index.index_files.pop(name, None)
        return
    index.index_files[name] = file_path
    if index.index_fingerprints.get(name) == fingerprint:
        return
    try:
        index.indexes[name] = filesystem.read_text(file_path)
    except (PermissionDeniedError, PermissionUnavailableError):
        raise
    except OSError as failure:
        index.indexes.pop(name, None)
        index.index_fingerprints.pop(name, None)
        logger.warning(
            "llm_wiki: skipping an unreadable index; path={path} reason={reason}",
            path=name,
            reason=str(failure),
        )
        return
    index.index_fingerprints[name] = fingerprint


def _index_facts(index: _MemoryIndex) -> tuple[str, ...]:
    """What the indexes miss, each fact true of the disk when this Step starts."""

    documents = set(index.documents)
    facts: list[str] = []
    for path, reason in sorted(index.diagnostics.items()):
        facts.append(f"{path} cannot be read: {reason}")
    directories_with_docs: dict[str, int] = {}
    for name in documents:
        directory = directory_of(name)
        directories_with_docs[directory] = directories_with_docs.get(directory, 0) + 1
    present_indexes = set(index.indexes)
    subdirectories = {
        directory_of(name)
        for name in (*documents, *present_indexes)
        if directory_of(name)
    }
    for directory, count in sorted(directories_with_docs.items()):
        if not directory:
            continue
        index_name = f"{directory}/{INDEX_FILE_NAME}"
        if index_name not in present_indexes:
            facts.append(
                f"{directory}/ holds {count} document"
                f"{'' if count == 1 else 's'} and no {INDEX_FILE_NAME}"
            )
    linked: dict[str, set[str]] = {name: set() for name in present_indexes}
    for index_name, text in index.indexes.items():
        from_directory = directory_of(index_name)
        for line in text.splitlines():
            destination = first_list_item_destination(line)
            if destination is None:
                continue
            try:
                resolved = resolve_store_link(
                    destination, from_directory=from_directory
                )
            except ValueError:
                facts.append(f"{index_name} links {destination}, which does not exist")
                continue
            linked[index_name].add(resolved)
            dest = destination.strip()
            is_directory = dest.endswith("/")
            exists = resolved in documents or resolved in present_indexes
            if is_directory:
                directory = directory_of(resolved)
                exists = exists or any(
                    name == directory or name.startswith(f"{directory}/")
                    for name in (*documents, *present_indexes)
                )
            if not exists:
                facts.append(f"{index_name} links {dest}, which does not exist")
    missing_index_dirs = {
        directory
        for directory, count in directories_with_docs.items()
        if directory and f"{directory}/{INDEX_FILE_NAME}" not in present_indexes
    }
    for name in sorted(documents):
        parent_index = index_name_for(name)
        parent_dir = directory_of(name)
        if parent_dir in missing_index_dirs:
            continue
        if parent_index not in present_indexes:
            continue
        if name not in linked.get(parent_index, set()):
            facts.append(f"{name} is not in {parent_index}")
    for directory in sorted(subdirectories):
        parent = directory_of(directory)
        parent_index = INDEX_FILE_NAME if not parent else f"{parent}/{INDEX_FILE_NAME}"
        directory_index = f"{directory}/{INDEX_FILE_NAME}"
        mentioned = False
        for resolved in linked.get(parent_index, set()):
            if resolved == directory_index or directory_of(resolved) == directory:
                mentioned = True
                break
        if not mentioned:
            facts.append(f"{directory}/ is not in {parent_index}")
    return tuple(facts)


def _scan(index: _MemoryIndex, filesystem: MemoryFilesystemPort) -> dict[str, Path]:
    """Every concept the store currently holds, by document path.

    The one place that decides what counts as a concept: any entry whose name
    ends in `.md`, other than a reserved name, at any depth, without following
    a symlinked directory. Index construction and revalidation both come
    through here, so a file excluded from indexing can never be read as a
    document that is permanently out of date.

    It also records the mtime of every directory it lists, and whether those
    mtimes can be trusted to reveal the next change. A directory changed
    within one tick of the file system's clock before this walk began may
    change again without its mtime moving, so such a walk is not trusted and
    the next read walks again.
    """

    root = index.root
    walk_started_ns = time.time_ns()
    found: dict[str, Path] = {}
    indexes: dict[str, Path] = {}
    directories: dict[Path, tuple[int, int, int, int, int]] = {}
    trusted = True
    pending = [root]
    while pending:
        directory_path = pending.pop()
        mtime_ns = _mtime_ns(directory_path, filesystem)
        if mtime_ns is None or mtime_ns >= walk_started_ns - _clock_tick_ns(mtime_ns):
            trusted = False
        fingerprint = _fingerprint(directory_path, filesystem)
        if fingerprint is not None:
            directories[directory_path] = fingerprint
        try:
            names = filesystem.list_directory(directory_path)
        except FileNotFoundError:
            continue
        for name in names:
            file_path = directory_path / name
            try:
                status = filesystem.status(file_path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if status.directory:
                pending.append(file_path)
                continue
            if not name.endswith(_MARKDOWN_SUFFIX):
                continue
            relative = file_path.relative_to(root).as_posix()
            if name == INDEX_FILE_NAME:
                indexes[relative] = file_path
                continue
            if name in RESERVED_FILE_NAMES:
                continue
            found[relative] = file_path
    present = dict(sorted(found.items()))
    index.present = present
    index.index_files = dict(sorted(indexes.items()))
    index.directories = directories
    index.directories_trusted = trusted
    return present


def _clock_tick_ns(mtime_ns: int) -> int:
    """The longest a file system's clock can stand still around this mtime.

    A whole-second mtime comes from a clock that may tick only once per second
    or two; any other mtime comes from a fine clock, whose tick a coarse
    kernel clock can still stretch to a few milliseconds.
    """

    if mtime_ns % 1_000_000_000 == 0:
        return _COARSE_CLOCK_TICK_NS
    return _FINE_CLOCK_TICK_NS


def _mtime_ns(path: Path, filesystem: MemoryFilesystemPort) -> int | None:
    try:
        return filesystem.status(path).mtime_ns
    except (PermissionDeniedError, PermissionUnavailableError):
        raise
    except OSError:
        return None


def _directories_unchanged(
    index: _MemoryIndex, filesystem: MemoryFilesystemPort
) -> bool:
    """Whether the last walk's answer still stands without listing anything."""

    if not index.directories_trusted:
        return False
    return all(
        _fingerprint(directory, filesystem) == fingerprint
        for directory, fingerprint in index.directories.items()
    )


def _fingerprint(
    file_path: Path, filesystem: MemoryFilesystemPort
) -> tuple[int, int, int, int, int] | None:
    try:
        status = filesystem.status(file_path)
    except (PermissionDeniedError, PermissionUnavailableError):
        raise
    except OSError:
        return None
    return (status.device, status.inode, status.mtime_ns, status.ctime_ns, status.size)


def _remember_fingerprint(
    index: _MemoryIndex,
    *,
    document_path: str,
    file_path: Path,
    filesystem: MemoryFilesystemPort,
) -> None:
    fingerprint = _fingerprint(file_path, filesystem)
    if fingerprint is None:
        index.fingerprints.pop(document_path, None)
        return
    index.fingerprints[document_path] = fingerprint


def _revalidate(index: _MemoryIndex, filesystem: MemoryFilesystemPort) -> bool:
    """Bring the index level with the store, and say whether anything moved.

    Only a document whose fingerprint changed is parsed again, and the store
    is walked only when a directory changed, so a store that has not been
    touched costs one `stat` per directory and per concept. Every `index.md`
    is fingerprinted the same way and never rewritten here.
    """

    present = (
        index.present
        if _directories_unchanged(index, filesystem)
        else _scan(index, filesystem)
    )
    moved = False
    for document_path in sorted(set(index.documents) | set(index.diagnostics)):
        if document_path in present:
            continue
        index.documents.pop(document_path, None)
        index.diagnostics.pop(document_path, None)
        index.fingerprints.pop(document_path, None)
        moved = True
    for document_path, file_path in present.items():
        fingerprint = _fingerprint(file_path, filesystem)
        if fingerprint is not None and index.fingerprints.get(document_path) == (
            fingerprint
        ):
            continue
        before = (
            index.documents.get(document_path),
            index.diagnostics.get(document_path),
        )
        _index_one_document(
            index,
            document_path=document_path,
            file_path=file_path,
            filesystem=filesystem,
        )
        _remember_fingerprint(
            index,
            document_path=document_path,
            file_path=file_path,
            filesystem=filesystem,
        )
        after = (
            index.documents.get(document_path),
            index.diagnostics.get(document_path),
        )
        if after != before:
            moved = True
    found_indexes = dict(index.index_files)
    for name in sorted(set(index.indexes) | set(found_indexes)):
        file_path = found_indexes.get(name)
        if file_path is None:
            index.indexes.pop(name, None)
            index.index_fingerprints.pop(name, None)
            index.index_files.pop(name, None)
            moved = True
            continue
        before = index.indexes.get(name)
        _read_one_index(index, name, file_path, filesystem)
        if index.indexes.get(name) != before:
            moved = True
    return moved


def _load_memory_index(root: Path, filesystem: MemoryFilesystemPort) -> _MemoryIndex:
    """Walk the store once. Only index construction may call this."""

    index = _MemoryIndex(root=root)
    for document_path, file_path in _scan(index, filesystem).items():
        _index_one_document(
            index,
            document_path=document_path,
            file_path=file_path,
            filesystem=filesystem,
        )
        _remember_fingerprint(
            index,
            document_path=document_path,
            file_path=file_path,
            filesystem=filesystem,
        )
    for name, file_path in index.index_files.items():
        _read_one_index(index, name, file_path, filesystem)
    return index


def _index_one_document(
    index: _MemoryIndex,
    *,
    document_path: str,
    file_path: Path,
    filesystem: MemoryFilesystemPort,
) -> None:
    """Bring one concept into the index, or record why it could not be.

    This is the filesystem and format boundary: below it a failure is an
    exception, above it a failure is one skipped document and one diagnostic.
    """

    try:
        record = parse_document(
            filesystem.read_text(file_path),
            path=document_path,
        )
    except FileNotFoundError:
        # A deletion, whether the event said so or the file went between the
        # event and this read. Testing existence first would only move the
        # race, never close it: the file can always vanish after the check and
        # before the open.
        index.documents.pop(document_path, None)
        index.diagnostics.pop(document_path, None)
        return
    except (PermissionDeniedError, PermissionUnavailableError):
        raise
    except _UNREADABLE_DOCUMENT_FAILURES as failure:
        index.documents.pop(document_path, None)
        index.diagnostics[document_path] = str(failure)
        logger.warning(
            "llm_wiki: skipping an unparsable memory document; "
            "path={path} file={file} reason={reason}",
            path=document_path,
            file=file_path.as_posix(),
            reason=str(failure),
        )
        return
    index.documents[document_path] = record
    index.diagnostics.pop(document_path, None)


def _weighted_fields(
    record: MemoryRecord,
    weights: WikiFieldWeights,
) -> tuple[tuple[float, str], ...]:
    return (
        (weights.title, record.title),
        (weights.tags, " ".join(record.tags)),
        (weights.path, _path_score_text(record.path)),
        (weights.description, record.description),
        (weights.body, record.content),
        (weights.type, record.type),
        (weights.resource, record.resource),
    )


def _path_score_text(path: str) -> str:
    """Path text a query term is scored against.

    The name carries `.md`; ranking must not treat the suffix as a match for
    the query word `md`.
    """

    if path.endswith(_MARKDOWN_SUFFIX):
        return path[: -len(_MARKDOWN_SUFFIX)]
    return path


def _record_score(
    record: MemoryRecord,
    terms: tuple[str, ...],
    weights: WikiFieldWeights,
) -> float:
    """Average, over the query's terms, of the best field each term reached."""

    if not terms:
        raise ValueError(
            "llm_wiki/store.py:_record_score: scoring requires at least one "
            f"query term; path={record.path!r}"
        )
    fields = tuple(
        (weight, text.casefold()) for weight, text in _weighted_fields(record, weights)
    )
    total = 0.0
    for term in terms:
        reached = tuple(weight for weight, text in fields if term in text)
        if reached:
            total += max(reached)
    return total / len(terms)


def _matched_body_lines(content: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    """The body lines that hold a query term, in order, up to the excerpt bound.

    Matching is the scorer's own: a term reaches a line when it occurs in the
    line's case-folded text. Collection stops once the lines hold more than a
    search excerpt shows, so a long body costs no more than a short one.
    """

    lines: list[str] = []
    held = 0
    for line in content.splitlines():
        text = line.strip()
        if not text:
            continue
        folded = text.casefold()
        if not any(term in folded for term in terms):
            continue
        lines.append(text)
        held += len(text)
        if held > MEMORY_SEARCH_EXCERPT_CHARS:
            break
    return tuple(lines)


def _passes_filters(record: MemoryRecord, filters: MemorySearchFilters | None) -> bool:
    if filters is None:
        return True
    if filters.type is not None and record.type != filters.type:
        return False
    if filters.path_prefix is not None and not record.path.startswith(
        filters.path_prefix
    ):
        return False
    return all(_carries_tag(record.tags, filter_tag) for filter_tag in filters.tags)


def _carries_tag(tags: Iterable[str], filter_tag: str) -> bool:
    return any(tag_matches_filter(tag, filter_tag) for tag in tags)


__all__ = [
    "INDEX_DIRECTORY_ROW_LIMIT",
    "INDEX_FILE_NAME",
    "OKF_VERSION",
    "RESERVED_FILE_NAMES",
    "LLMWikiStore",
    "MemoryDiagnostic",
    "MemoryIndexDirectoryRowLimit",
    "UnreadableMemoryDocument",
    "tag_matches_filter",
]
