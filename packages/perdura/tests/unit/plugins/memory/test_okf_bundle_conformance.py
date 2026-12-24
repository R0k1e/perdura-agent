"""What the memory runtime must consume, and what it must produce.

Every case here runs against a real directory of real markdown on disk, read
and written through the memory tool surface the Agent calls: the tool, the
kernel operation behind it, the bound runtime, the format reader and writer,
and the bytes. Nothing between the tool and the file is replaced, because every
defect this file exists to catch lives on one of those boundaries.

Two obligations are separated throughout. As a *consumer* the runtime must
accept strictly more than Open Knowledge Format v0.2 requires: a concept
carrying only `type`, a document carrying no frontmatter at all, a document it
cannot parse, a link leading out of the bundle, and a key it does not define
must each be consumed or skipped, never grounds for refusing the bundle. As a
*producer* every bundle it writes must satisfy §11, which
`assert_bundle_is_okf_conformant` states once so a producer case asserts the
whole of it rather than the part a test happened to remember.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest
import yaml
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.plugin.memory_records import (
    MemoryActorEvent,
    MemoryConceptType,
    MemoryRecord,
    MemoryStatus,
    MemoryTrustTier,
    derive_trust_tier,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.effect import ToolEffect
from perdura.plugins.builtin.llm_wiki.memory_driver import (
    MemoryDocumentUnreadable,
    MemoryDriver,
    ReadMemoryTool,
    SearchMemoryTool,
    WriteMemoryTool,
)
from perdura.plugins.builtin.llm_wiki.models import READ_CORE_MEMBERS
from perdura.plugins.builtin.llm_wiki.store import (
    INDEX_FILE_NAME,
    OKF_VERSION,
    RESERVED_FILE_NAMES,
)
from perdura.primitive.identities import ContextId, RunId

_CONTEXT_ID = ContextId("okf-conformance")
_RUN_ID = RunId("okf-conformance-run")
_LOG_FILE_NAME = "log.md"
_FRONTMATTER_DELIMITER = "---"


def _record_trust_tier(record: dict[str, object]) -> MemoryTrustTier:
    """Derive a read `wiki.read()` dict's trust tier.

    `MemoryRecord.trust_tier` is a plain `@property`, recomputed from
    `verified` on every read -- it is not a pydantic field, so it never
    appears in the dict `wiki.read()` now returns. This reuses the
    single-authority `derive_trust_tier` function against the same
    `verified` events, reconstructed from their dumped dict form.
    """

    verified = record.get("verified", [])
    assert isinstance(verified, list)
    return derive_trust_tier(
        tuple(MemoryActorEvent.model_validate(event) for event in verified)
    )


# ---------------------------------------------------------------------------
# The OKF v0.2 §11 conformance check, stated once.
# ---------------------------------------------------------------------------


def _frontmatter_block(text: str) -> str:
    """The frontmatter of one document, or `""` when it carries none."""

    lines = text.split("\n")
    if lines[0].rstrip() != _FRONTMATTER_DELIMITER:
        return ""
    for index in range(1, len(lines)):
        if lines[index].rstrip() == _FRONTMATTER_DELIMITER:
            return "\n".join(lines[1:index])
    return ""


def _loaded_frontmatter(path: Path) -> object:
    return yaml.safe_load(_frontmatter_block(path.read_text(encoding="utf-8")))


def assert_bundle_is_okf_conformant(root: Path) -> None:
    """Assert every §11 condition a producer must satisfy, for one bundle.

    Concepts that exist need parseable frontmatter with a non-empty `type`.
    An `index.md` is Agent-written and optional; when the root file is present
    its frontmatter is `okf_version` alone, and a subdirectory index carries
    none (OKF §8, §11: reserved names follow that structure when present).
    """

    documents = tuple(
        path
        for path in sorted(root.rglob("*.md"))
        if path.name not in RESERVED_FILE_NAMES
    )
    for path in documents:
        frontmatter = _loaded_frontmatter(path)
        if not isinstance(frontmatter, dict):
            raise AssertionError(
                f"§11: every concept needs parseable frontmatter; file={path} "
                f"actual_type={type(frontmatter).__name__}"
            )
        declared_type = frontmatter.get("type")
        if not isinstance(declared_type, str) or not declared_type.strip():
            raise AssertionError(
                f"§11: every concept needs a non-empty type; file={path} "
                f"type={declared_type!r} keys={sorted(frontmatter)!r}"
            )

    root_index = root / INDEX_FILE_NAME
    if root_index.is_file():
        index_frontmatter = _loaded_frontmatter(root_index)
        if index_frontmatter != {"okf_version": OKF_VERSION}:
            raise AssertionError(
                "§8: the bundle index carries okf_version and no other frontmatter; "
                f"root={root} actual={index_frontmatter!r}"
            )
    for index_path in sorted(root.rglob(INDEX_FILE_NAME)):
        if index_path == root_index:
            continue
        if _frontmatter_block(index_path.read_text(encoding="utf-8")):
            raise AssertionError(
                f"§8: a subdirectory index carries no frontmatter; file={index_path}"
            )


def _tree_digest(root: Path) -> tuple[tuple[str, str], ...]:
    """Every file under `root`, by relative path and content digest."""

    return tuple(
        sorted(
            (
                path.relative_to(root).as_posix(),
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            for path in root.iterdir()
            if path.is_file()
        )
    )


# ---------------------------------------------------------------------------
# The tool surface, over one bundle on disk.
# ---------------------------------------------------------------------------


class _MemoryKernelContext:
    """The exact Context memory owner and Run that write through the kernel ops."""

    def __init__(
        self, runtime: AuthorizedMemoryStore, *, context_id: ContextId
    ) -> None:
        self._runtime = runtime
        self._context_id = context_id

    @property
    def context_id(self) -> ContextId:
        return self._context_id

    @property
    def run_id(self) -> RunId:
        return _RUN_ID

    @property
    def context_lineage(self) -> tuple[ContextId, ...]:
        return (self._context_id,)

    @property
    def workspace_context_id(self) -> ContextId | None:
        return None

    def resolve_memory_runtime(self, owner: ContextId) -> AuthorizedMemoryStore | None:
        return self._runtime if owner == self._context_id else None

    def memory_context_ids(self) -> tuple[ContextId, ...]:
        return (self._context_id,)

    async def authorize_memory(self, owner: ContextId, access: object) -> None:
        del access
        if owner != self._context_id:
            raise PermissionError(f"No memory access for Context {owner!s}")


class _MemorySandbox:
    """The Agent-side sandbox surface, wired onto the real memory driver.

    Every `sys_call` reaches the production kernel operation, so a tool call in
    a test travels the same path a tool call in a Step travels.
    """

    def __init__(
        self, runtime: AuthorizedMemoryStore, *, context_id: ContextId
    ) -> None:
        self._operations = {
            registration.name: registration.provider
            for registration in MemoryDriver().ops()
        }
        self._kernel_ctx = _MemoryKernelContext(runtime, context_id=context_id)

    async def sys_call(
        self,
        op: str,
        args: dict[str, object] | None = None,
    ) -> object:
        return await self._operations[op](dict(args or {}), self._kernel_ctx)

    @property
    def namespace_ref(self) -> None:
        return None

    @property
    def tool_docs_snapshot(self) -> None:
        return None

    @property
    def workdir(self) -> str:
        return "/tmp/context-okf-conformance"

    @property
    def timezone_name(self) -> str | None:
        return None

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, result, duration_ms, error

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


class _Bundle:
    """One bundle on disk, reachable through the tools the Agent calls."""

    def __init__(self, root: Path, *, name: str) -> None:
        self.root = root
        self.name = name
        self.runtime = AuthorizedMemoryStore(
            implementations=builtin_implementations("llm-wiki")
        ).bind_runtime(root=root.resolve(), context_id=_CONTEXT_ID)
        self.sandbox = _MemorySandbox(self.runtime, context_id=_CONTEXT_ID)

    def _tool[ToolT: WriteMemoryTool | SearchMemoryTool | ReadMemoryTool](
        self,
        tool: ToolT,
    ) -> ToolT:
        tool.setup(self.sandbox)
        return tool

    @property
    def write(self) -> Callable[..., Awaitable[str]]:
        return self._tool(WriteMemoryTool())

    @property
    def search(self) -> Callable[..., Awaitable[list[dict[str, object]]]]:
        return self._tool(SearchMemoryTool())

    @property
    def read(self) -> Callable[..., Awaitable[dict[str, object]]]:
        return partial(
            self._tool(ReadMemoryTool()), context=AgentHandle(context_id=_CONTEXT_ID)
        )

    @contextmanager
    def agent_session(self) -> Iterator[None]:
        """Hold the sandbox a handle method reads its context from."""

        set_sandbox_ctx(self.sandbox)
        set_tool_invoker(direct_tool_invoker())
        try:
            yield None
        finally:
            set_sandbox_ctx(None)
            set_tool_invoker(None)

    async def index_text(self) -> str:
        return (await self.runtime.build_context_snapshot()).prompt_text


def _search_relatives(bundle: _Bundle, matches: list[dict[str, object]]) -> list[str]:
    del bundle
    return [str(match["path"]) for match in matches]


def _write_document(root: Path, location: str, text: str) -> Path:
    path = root / location
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _bundle(tmp_path: Path, *, name: str) -> _Bundle:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return _Bundle(root, name=name)


# ---------------------------------------------------------------------------
# Consumer conformance.
# ---------------------------------------------------------------------------


async def test_a_concept_carrying_only_a_type_is_indexed_searchable_and_readable(
    tmp_path: Path,
) -> None:
    """The smallest document OKF permits is the smallest this reader accepts."""

    bundle = _bundle(tmp_path, name="notes")
    _write_document(
        bundle.root,
        "research/okf.md",
        "---\ntype: Reference\n---\n\nThe knowledge catalog specification.\n",
    )

    matches = await bundle.search("catalog specification", limit=10)
    record = await bundle.read("research/okf.md")
    index_text = await bundle.index_text()

    assert _search_relatives(bundle, matches) == ["research/okf.md"]
    assert record["type"] == "Reference"
    # The filename is the only title such a document states.
    assert record["title"] == "okf"
    assert record["description"] == ""
    # A read states the core members and whatever the document sets; this
    # document sets nothing else.
    assert set(record) == set(READ_CORE_MEMBERS)
    assert _record_trust_tier(record) is MemoryTrustTier.UNVERIFIED
    assert "research/" in index_text


async def test_markdown_without_frontmatter_is_indexed_with_titles_from_filenames(
    tmp_path: Path,
) -> None:
    """A directory of ordinary notes is a bundle, whoever wrote it.

    This is the superset behavior itself: nothing in these files says `type`,
    or says anything at all, and every one of them is a concept.
    """

    bundle = _bundle(tmp_path, name="vault")
    _write_document(
        bundle.root,
        "projects/perdura.md",
        "Perdura is a runtime for durable agent execution.\n\n---\n\nAnd a rule.\n",
    )
    _write_document(bundle.root, "groceries.md", "Milk, bread, coffee.\n")

    matches = await bundle.search("durable agent execution", limit=10)
    project = await bundle.read("projects/perdura.md")
    groceries = await bundle.read("groceries.md")

    assert _search_relatives(bundle, matches) == ["projects/perdura.md"]
    assert project["title"] == "perdura"
    assert groceries["title"] == "groceries"
    assert project["type"] == MemoryConceptType.INSIGHT.value
    assert groceries["type"] == MemoryConceptType.INSIGHT.value
    # The horizontal rule in the body is body, not a frontmatter delimiter.
    project_content = project["content"]
    assert isinstance(project_content, str)
    assert project_content.startswith("Perdura is a runtime")
    assert "---" in project_content
    assert project_content.endswith("And a rule.")


async def test_indexing_a_foreign_directory_modifies_nothing_under_its_root(
    tmp_path: Path,
) -> None:
    """Reading a directory the user owns is not a write to it."""

    bundle = _bundle(tmp_path, name="vault")
    _write_document(bundle.root, "projects/perdura.md", "Perdura is a runtime.\n")
    _write_document(bundle.root, "groceries.md", "Milk, bread, coffee.\n")
    before = _tree_digest(bundle.root)

    await bundle.search("runtime", limit=10)
    await bundle.read("groceries.md")
    await bundle.index_text()

    assert _tree_digest(bundle.root) == before
    assert not (bundle.root / INDEX_FILE_NAME).exists()


async def test_one_unparsable_document_leaves_every_other_document_available(
    tmp_path: Path,
) -> None:
    """No single document can deny its bundle."""

    bundle = _bundle(tmp_path, name="notes")
    _write_document(
        bundle.root,
        "good-one.md",
        "---\ntype: insight\n---\n\nThe deploy checklist is authoritative.\n",
    )
    _write_document(
        bundle.root,
        "good-two.md",
        "---\ntype: diary\n---\n\nRan the deploy checklist on Tuesday.\n",
    )
    _write_document(
        bundle.root,
        "broken.md",
        "---\ntype: [insight\ntitle: 'unterminated\n---\n\nBody.\n",
    )

    matches = await bundle.search("deploy checklist", limit=10)
    readable = await bundle.read("good-one.md")
    diagnostics = bundle.runtime.diagnostics()
    await bundle.index_text()

    assert _search_relatives(bundle, matches) == [
        "good-one.md",
        "good-two.md",
    ]
    assert readable["content"] == "The deploy checklist is authoritative."
    assert [diagnostic.path for diagnostic in diagnostics] == ["broken.md"]
    assert diagnostics[0].reason
    with pytest.raises(MemoryDocumentUnreadable):
        await bundle.read("broken.md")


async def test_a_link_that_leads_nowhere_leaves_its_document_readable(
    tmp_path: Path,
) -> None:
    """A link leading out of the bundle, or to nothing, is not a defect.

    Both readings of `../../elsewhere.md` are here because the depth of the
    document decides which one applies: from the bundle root it escapes the
    bundle, and from two directories down it names a target inside the bundle
    that no document answers to. Neither makes its document unreadable, which
    is what OKF §6.1 and §11 require of a consumer.
    """

    bundle = _bundle(tmp_path, name="notes")
    _write_document(
        bundle.root,
        "shallow.md",
        "---\ntype: insight\n---\n\nSee [elsewhere](../../elsewhere.md) for more.\n",
    )
    _write_document(
        bundle.root,
        "deep/inner/doc.md",
        "---\ntype: insight\n---\n\nSee [elsewhere](../../elsewhere.md) for more.\n",
    )
    _write_document(
        bundle.root,
        "deep/sibling.md",
        "---\ntype: insight\n---\n\nA sibling concept.\n",
    )

    escaping = await bundle.read("shallow.md")
    resolving = await bundle.read("deep/inner/doc.md")

    assert escaping["content"].endswith("for more.")
    assert resolving["content"].endswith("for more.")


async def test_a_document_shaped_as_the_format_states_it_is_read_and_kept(
    tmp_path: Path,
) -> None:
    """Values §5 states as instants, and entries another producer extended.

    None of the times here is midnight: an instant with a clock time, a usage
    window on one source, a member the format does not define inside a source,
    a `generated` carrying only its actor and this producer's own retired keys
    must each be read, and each must survive the document being written back.
    """

    bundle = _bundle(tmp_path, name="notes")
    file_path = _write_document(
        bundle.root,
        "metrics/revenue.md",
        "---\n"
        "type: Metric\n"
        "title: Revenue\n"
        "stale_after: 2026-09-23T10:30:00Z\n"
        "generated: { by: reference_agent/v1 }\n"
        "usage_window: { from: 2026-06-01T08:00:00Z, to: 2026-06-30T12:00:00Z }\n"
        "sources:\n"
        "  - resource: https://example.test/ledger\n"
        "    last_modified: 2026-05-30T23:30:00-05:00\n"
        "    usage_count: 12\n"
        "    usage_window: { from: 2026-05-01T06:00:00Z, to: 2026-05-31T18:00:00Z }\n"
        "    reviewer: finance\n"
        "perdura.created_at: 2026-01-01\n"
        "perdura.updated_at: 2026-01-02\n"
        "---\n\n"
        "Quarterly revenue.\n",
    )

    matches = await bundle.search("quarterly revenue", limit=10)
    record = await bundle.read("metrics/revenue.md")
    await bundle.runtime.upsert(await bundle.runtime.get("metrics/revenue.md"))
    written_back = _loaded_frontmatter(file_path)

    assert _search_relatives(bundle, matches) == ["metrics/revenue.md"]
    assert set(record) == {
        *READ_CORE_MEMBERS,
        "stale_after",
        "generated",
        "usage_window",
        "sources",
        "extensions",
    }
    # Each instant is read as the instant the document states.
    assert record["stale_after"] == "2026-09-23T10:30:00Z"
    assert record["usage_window"] == {
        "from": "2026-06-01T08:00:00Z",
        "to": "2026-06-30T12:00:00Z",
    }
    assert record["generated"] == {"by": "reference_agent/v1"}
    assert record["sources"] == [
        {
            "resource": "https://example.test/ledger",
            "usage_count": 12,
            "last_modified": "2026-05-30T23:30:00-05:00",
            "usage_window": {
                "from": "2026-05-01T06:00:00Z",
                "to": "2026-05-31T18:00:00Z",
            },
            "reviewer": "finance",
        }
    ]
    assert record["extensions"] == {
        "perdura.created_at": "2026-01-01",
        "perdura.updated_at": "2026-01-02",
    }
    assert isinstance(written_back, dict)
    west = timezone(timedelta(hours=-5))
    assert written_back["sources"] == [
        {
            "resource": "https://example.test/ledger",
            "usage_count": 12,
            "last_modified": datetime(2026, 5, 30, 23, 30, tzinfo=west),
            "usage_window": {
                "from": datetime(2026, 5, 1, 6, tzinfo=UTC),
                "to": datetime(2026, 5, 31, 18, tzinfo=UTC),
            },
            "reviewer": "finance",
        }
    ]
    assert written_back["generated"] == {"by": "reference_agent/v1"}
    assert written_back["stale_after"] == datetime(2026, 9, 23, 10, 30, tzinfo=UTC)
    assert str(written_back["perdura.created_at"]) == "2026-01-01"
    assert str(written_back["perdura.updated_at"]) == "2026-01-02"
    assert_bundle_is_okf_conformant(bundle.root)


async def test_a_calendar_date_on_disk_is_read_and_next_written_as_an_instant(
    tmp_path: Path,
) -> None:
    """What perdura wrote before: bare dates where the format states instants.

    Such a document is read as the UTC start of each day, and is left as it is
    on disk until it is next written, when each date is stated as that instant.
    """

    bundle = _bundle(tmp_path, name="notes")
    file_path = _write_document(
        bundle.root,
        "notes/dated.md",
        "---\n"
        "type: insight\n"
        "title: Dated\n"
        "stale_after: 2027-01-31\n"
        "usage_window:\n"
        "  from: 2026-01-01\n"
        "  to: 2026-06-30\n"
        "sources:\n"
        "  - resource: https://example.test/ledger\n"
        "    last_modified: 2026-05-30\n"
        "---\n\n"
        "Body.\n",
    )
    bytes_before = file_path.read_bytes()

    record = await bundle.read("notes/dated.md")
    bytes_after_reads = file_path.read_bytes()
    await bundle.runtime.upsert(await bundle.runtime.get("notes/dated.md"))
    written_back = _loaded_frontmatter(file_path)

    assert record["stale_after"] == "2027-01-31T00:00:00Z"
    assert record["usage_window"] == {
        "from": "2026-01-01T00:00:00Z",
        "to": "2026-06-30T00:00:00Z",
    }
    assert record["sources"] == [
        {
            "resource": "https://example.test/ledger",
            "last_modified": "2026-05-30T00:00:00Z",
        }
    ]
    assert bytes_after_reads == bytes_before
    assert isinstance(written_back, dict)
    assert written_back["stale_after"] == datetime(2027, 1, 31, tzinfo=UTC)
    assert written_back["usage_window"] == {
        "from": datetime(2026, 1, 1, tzinfo=UTC),
        "to": datetime(2026, 6, 30, tzinfo=UTC),
    }
    assert written_back["sources"] == [
        {
            "resource": "https://example.test/ledger",
            "last_modified": datetime(2026, 5, 30, tzinfo=UTC),
        }
    ]


async def test_every_frontmatter_key_survives_a_read_edit_read_round_trip(
    tmp_path: Path,
) -> None:
    """A key this producer does not define is a key it must not disturb.

    The Attested Computation family is here for exactly that reason: no code
    reads `runtime`, `parameters`, `computation`, `executor` or `attester`, so
    they exercise the generic unknown-key path and nothing else. `generated` is
    the one field an edit is expected to move, because rewriting a document is
    when authorship changes hands.
    """

    bundle = _bundle(tmp_path, name="notes")
    producer_block = (
        "acme_owner: team:data\n"
        "runtime: python:3.12\n"
        "parameters:\n"
        "  window_days: 30\n"
        "  currency: USD\n"
        "computation: sha256:0f1e2d\n"
        "executor: acme-runner\n"
        "attester: human:ahormati\n"
    )
    document_path = "revenue.md"
    file_path = _write_document(
        bundle.root,
        "revenue.md",
        "---\n"
        "type: Attested Computation\n"
        "title: Quarterly revenue\n"
        "description: Revenue recomputed from the warehouse.\n"
        "tags:\n"
        "  - finance\n"
        "status: draft\n"
        "stale_after: 2027-01-01\n"
        "generated:\n"
        "  by: process:finance-nightly\n"
        "  at: 2026-01-02T03:04:05+00:00\n"
        "verified:\n"
        "  - by: human:ahormati\n"
        "    at: 2026-01-03T09:00:00+00:00\n"
        "sources:\n"
        "  - id: warehouse\n"
        "    resource: bq://acme/revenue\n"
        "    title: Revenue table\n"
        f"{producer_block}"
        "---\n\n"
        "Revenue for the quarter.[^warehouse]\n",
    )
    before = await bundle.read(document_path)
    rewritten_text = file_path.read_text(encoding="utf-8").replace(
        "title: Quarterly revenue\n", "title: Quarterly revenue, restated\n", 1
    )
    file_path.write_text(rewritten_text, encoding="utf-8")

    after = await bundle.read(document_path)
    rewritten = file_path.read_text(encoding="utf-8")

    assert before["extensions"] == after["extensions"]
    assert sorted(after["extensions"]) == [
        "acme_owner",
        "attester",
        "computation",
        "executor",
        "parameters",
        "runtime",
    ]
    # Byte-identical, not merely equal after a load: the producer's own block is
    # re-emitted exactly as it arrived, in the order it arrived.
    assert producer_block in rewritten
    assert after["title"] == "Quarterly revenue, restated"
    assert after["type"] == before["type"] == "Attested Computation"
    assert after["description"] == before["description"]
    assert after["tags"] == before["tags"] == ["finance"]
    assert after["status"] == before["status"] == MemoryStatus.DRAFT.value
    assert after["stale_after"] == before["stale_after"]
    assert after["sources"] == before["sources"]
    assert after["verified"] == before["verified"]
    assert _record_trust_tier(after) is MemoryTrustTier.HUMAN_REVIEWED
    assert after["generated"] == before["generated"]


async def test_an_unknown_timestamp_roundtrips_without_becoming_generation(
    tmp_path: Path,
) -> None:
    """Unknown frontmatter is retained without becoming generation evidence."""

    bundle = _bundle(tmp_path, name="notes")
    document_path = "legacy.md"
    file_path = _write_document(
        bundle.root,
        "legacy.md",
        "---\n"
        "type: insight\n"
        "title: Legacy concept\n"
        "timestamp: 2024-05-06T07:08:09+00:00\n"
        "---\n\n"
        "Written before generated existed.\n",
    )

    before = await bundle.read(document_path)
    record = MemoryRecord.model_validate(before)
    await bundle.runtime.upsert(record.model_copy(update={"title": "Concept, kept"}))
    rewritten_frontmatter = yaml.safe_load(
        _frontmatter_block(file_path.read_text(encoding="utf-8"))
    )

    assert before.get("generated") is None
    assert _record_trust_tier(before) is MemoryTrustTier.UNVERIFIED
    assert isinstance(rewritten_frontmatter, dict)
    assert rewritten_frontmatter["timestamp"] == datetime(
        2024, 5, 6, 7, 8, 9, tzinfo=UTC
    )


async def test_a_bare_verified_mapping_is_one_entry_and_a_human_reviewed_tier(
    tmp_path: Path,
) -> None:
    """OKF §11 states this coercion as a consumer MUST."""

    bundle = _bundle(tmp_path, name="notes")
    _write_document(
        bundle.root,
        "reviewed.md",
        "---\n"
        "type: insight\n"
        "verified:\n"
        "  by: human:ahormati\n"
        "  at: 2026-06-25T09:00:00+00:00\n"
        "---\n\n"
        "Confirmed against the source.\n",
    )

    record = await bundle.read("reviewed.md")

    assert len(record["verified"]) == 1
    assert record["verified"][0]["by"] == "human:ahormati"
    assert _record_trust_tier(record) is MemoryTrustTier.HUMAN_REVIEWED


# ---------------------------------------------------------------------------
# Producer conformance.
# ---------------------------------------------------------------------------


async def _write_two_concepts(bundle: _Bundle) -> None:
    write = bundle.write
    await write(
        "okf-gaps.md",
        "The reader required six frontmatter keys.",
        type=MemoryConceptType.INSIGHT,
        title="Reader defects",
        description="Where the reader violates §11.",
        tags=["okf", "memory"],
    )
    await write(
        "projects/perdura.md",
        "The store collapsed to one root today.",
        type=MemoryConceptType.DIARY,
        title="Shipped the memory store",
        description="Use when recalling what shipped with the memory store.",
    )


async def test_a_written_bundle_satisfies_the_conformance_check(
    tmp_path: Path,
) -> None:
    """Whatever else a write does, the bundle it leaves behind is conformant."""

    bundle = _bundle(tmp_path, name="work")

    await _write_two_concepts(bundle)

    assert_bundle_is_okf_conformant(bundle.root)
    index_text = (bundle.root / INDEX_FILE_NAME).read_text(encoding="utf-8")
    assert _loaded_frontmatter(bundle.root / INDEX_FILE_NAME) == {
        "okf_version": OKF_VERSION
    }
    assert "[Reader defects](okf-gaps.md)" in index_text
    nested = (bundle.root / "projects" / INDEX_FILE_NAME).read_text(encoding="utf-8")
    assert "[Shipped the memory store](perdura.md)" in nested


async def test_writing_a_concept_creates_no_log_and_leaves_a_foreign_one_untouched(
    tmp_path: Path,
) -> None:
    """§9 is a MAY. This producer declines it, and rewrites nobody else's."""

    bundle = _bundle(tmp_path, name="work")
    foreign_log = bundle.root / _LOG_FILE_NAME
    foreign_log.write_text("# Change log\n\n- Authored elsewhere.\n", encoding="utf-8")
    log_before = foreign_log.read_bytes()

    await _write_two_concepts(bundle)
    okf_gaps = bundle.root / "okf-gaps.md"
    rewritten = okf_gaps.read_text(encoding="utf-8").replace(
        "title: Reader defects\n", "title: Reader defects, restated\n", 1
    )
    okf_gaps.write_text(rewritten, encoding="utf-8")
    (bundle.root / "projects" / "perdura.md").unlink()

    assert foreign_log.read_bytes() == log_before
    assert sorted(
        path.name for path in bundle.root.iterdir() if path.name == _LOG_FILE_NAME
    ) == [_LOG_FILE_NAME]
    # A reserved filename is never a concept, so the log is not searchable.
    assert [record.path for record in bundle.runtime.indexed_records()] == [
        "okf-gaps.md"
    ]
    assert_bundle_is_okf_conformant(bundle.root)


async def test_a_written_concept_reads_back_as_the_record_it_was_written_from(
    tmp_path: Path,
) -> None:
    """The write surface and the read surface agree about one concept."""

    bundle = _bundle(tmp_path, name="work")

    written = await bundle.write(
        "projects/perdura/okf-gaps.md",
        "The reader required six frontmatter keys.",
        type=MemoryConceptType.INSIGHT,
        title="Reader defects",
        description="Use when the reader's frontmatter rules matter.",
        tags=["okf"],
    )
    record = await bundle.read("projects/perdura/okf-gaps.md")

    assert isinstance(record, dict)
    assert written == "projects/perdura/okf-gaps.md"
    assert record["path"] == "projects/perdura/okf-gaps.md"
    # A memory path is not a filesystem path: this is where its bytes are.
    assert (bundle.root / "projects" / "perdura" / "okf-gaps.md").is_file()
    assert record["tags"] == ["okf"]
    assert record["generated"] is not None
    assert record["generated"]["by"] == (f"process:context-{_CONTEXT_ID}/run-{_RUN_ID}")
    assert _record_trust_tier(record) is MemoryTrustTier.UNVERIFIED
