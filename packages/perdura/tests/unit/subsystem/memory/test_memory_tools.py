"""Behavior tests for the Agent-facing memory tool surface.

Every test drives the real tools against a real store over a temporary root,
so what is asserted is what an Agent would observe: the bytes that land, the
fields that come back, and the refusals that name what they refused.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest
import yaml
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_path import (
    MemoryNameMissingSuffix,
    MemoryOwnerMismatch,
    MemoryPathOutsideStores,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.memory_records import (
    MEMORY_SEARCH_EXCERPT_CHARS,
    MemoryConceptType,
    MemoryStatus,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.definition import Tool
from perdura.plugins.builtin.llm_wiki import memory_driver
from perdura.plugins.builtin.llm_wiki.docs import get_module_shape_docs
from perdura.plugins.builtin.llm_wiki.memory_driver import (
    MemoryBackendMissing,
    MemoryDescriptionRequired,
    MemoryDriver,
    MemoryEntryNotFound,
    MemoryOwnerUnknown,
    MemoryPagingInvalid,
    ReadMemoryTool,
    SearchMemoryTool,
    WriteMemoryTool,
)
from perdura.plugins.builtin.llm_wiki.models import READ_CORE_MEMBERS
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import ContextId, OperationId, RunId
from perdura.primitive.text import clip_cell

_RUN_ID = RunId("5108f9d23165f7c82ef400de")
_OPERATION_ID = OperationId("memory-call")
_CONTEXT_ID = ContextId("personal")
_OTHER_CONTEXT_ID = ContextId("research")
_CONTEXT = AgentHandle(context_id=_CONTEXT_ID)
_OTHER_CONTEXT = AgentHandle(context_id=_OTHER_CONTEXT_ID)
_RETIRED_KERNEL_OPS = frozenset(
    {
        "memory.update_entry",
        "memory.delete_entry",
        "memory.append_entry",
    }
)
_REMAINING_KERNEL_OPS = frozenset(
    {
        "memory.write_entry",
        "memory.read_entry",
        "memory.search_entries",
    }
)


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    """Supply the invocation seam these provider callables require.

    Visible tool invocation goes through a runtime-owned invoker so concurrent
    calls keep their own attribution. These tests drive the provider callables
    directly, with no runtime to install one, so they supply the direct invoker
    instead of the bookkeeping one.
    """

    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@dataclass(frozen=True)
class _KernelCtx:
    """The Step facts the memory kernel ops read, and nothing else.

    Runtime lookup supplies bound Context stores without rebuilding them.
    This direct provider seam does not exercise Host authorization.
    """

    runtimes: Mapping[ContextId, MemoryRuntime | None]
    context_id: ContextId = _CONTEXT_ID
    run_id: RunId = _RUN_ID
    operation_id: OperationId = _OPERATION_ID
    # Root first: a write's scope resolves the workspace store from it.
    context_lineage: tuple[ContextId, ...] = (_CONTEXT_ID,)
    workspace_context_id: ContextId | None = None

    def memory_context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.runtimes)

    def resolve_memory_runtime(self, owner: ContextId) -> MemoryRuntime | None:
        return self.runtimes.get(owner)

    async def authorize_memory(self, owner: ContextId, access: FileAccess) -> None:
        """This provider seam has no Host; actual grants are tested at runtime."""


class _SandboxCtx:
    """A sandbox context whose one syscall reaches the real kernel ops."""

    def __init__(self, driver: MemoryDriver, *, kernel_ctx: _KernelCtx) -> None:
        self._driver = driver
        self._kernel_ctx = kernel_ctx
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.grants: list[tuple[str, str]] = []

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        arguments = dict(args or {})
        self.calls.append((op, arguments))
        providers = {
            registration.name: registration.provider
            for registration in self._driver.ops()
        }
        provider = providers.get(op)
        if provider is None:
            raise AssertionError(f"no memory kernel op is registered under {op!r}")
        return await provider(arguments, self._kernel_ctx)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        self.grants.append((path, sha256))


@dataclass(frozen=True)
class _Surface:
    """One wired memory surface: the store, the driver, and the sandbox seam."""

    store: AuthorizedMemoryStore
    ctx: _SandboxCtx
    root: Path

    def write_tool(
        self, context: AgentHandle | None = _CONTEXT
    ) -> Callable[..., Awaitable[str]]:
        tool = WriteMemoryTool()
        tool.setup(self.ctx)
        if context is None:
            return tool
        # The writer's lineage places the stores: the workspace store is the
        # other Context where there is one, and Personal is the owner's.
        scope = "workspace" if context == _OTHER_CONTEXT else "personal"
        return partial(tool, scope=scope)

    def search_tool(self) -> Callable[..., Awaitable[list[dict[str, object]]]]:
        tool = SearchMemoryTool()
        tool.setup(self.ctx)
        return tool

    def read_tool(
        self, context: AgentHandle = _CONTEXT
    ) -> Callable[..., Awaitable[dict[str, object]]]:
        tool = ReadMemoryTool()
        tool.setup(self.ctx)
        return partial(tool, context=context)

    def read_hit_tool(self) -> ReadMemoryTool:
        """The read tool with no store stated, as a search hit is read."""

        tool = ReadMemoryTool()
        tool.setup(self.ctx)
        return tool

    def file_for(self, location: str) -> Path:
        name = location if location.endswith(".md") else f"{location}.md"
        return (self.root / name).resolve()


def _hit_paths(hits: list[dict[str, object]]) -> list[object]:
    """The name each hit carries, in the order the search ranked them."""

    return [hit["path"] for hit in hits]


def _surface(tmp_path: Path, *, run_id: RunId = _RUN_ID) -> _Surface:
    root = tmp_path / "memory-store"
    root.mkdir(parents=True, exist_ok=True)
    store = AuthorizedMemoryStore(
        root,
        implementations=builtin_implementations("llm-wiki"),
        context_id=_CONTEXT_ID,
    )
    driver = MemoryDriver()
    ctx = _SandboxCtx(
        driver,
        kernel_ctx=_KernelCtx(runtimes={_CONTEXT_ID: store}, run_id=run_id),
    )
    set_sandbox_ctx(ctx)
    return _Surface(store=store, ctx=ctx, root=root)


async def _write_concept(
    surface: _Surface,
    *,
    path: object = "projects/perdura/okf-gaps.md",
    title: str = "Reader defects",
    content: str = "The reader requires six frontmatter keys.",
    description: str = "Use when reading how the reader treats frontmatter.",
    context: AgentHandle = _CONTEXT,
    **fields: object,
) -> str:
    tool = surface.write_tool(context)
    return await tool(
        path=path,
        type=MemoryConceptType.INSIGHT,
        title=title,
        content=content,
        description=description,
        **fields,
    )


class TestWriteCallContracts:
    async def test_write_accepts_the_declared_enum_members(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        for concept_type in MemoryConceptType:
            for status in MemoryStatus:
                path = f"{concept_type.value}-{status.value}.md"
                await surface.write_tool()(
                    path=path,
                    type=concept_type,
                    title="Enum values",
                    content="Body.",
                    description="Use when inspecting enum values.",
                    status=status,
                )
                record = await surface.read_tool()(path)
                assert record["type"] == concept_type.value
                assert record.get("status", MemoryStatus.STABLE.value) == status.value

    async def test_write_returns_the_name(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        assert await _write_concept(surface) == "projects/perdura/okf-gaps.md"

    async def test_search_returns_readable_hits(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        written = await _write_concept(surface)
        hits = await surface.search_tool()("Reader defects")
        assert isinstance(hits, list)
        assert _hit_paths(hits) == [written]
        assert await surface.read_hit_tool()(hits[0]) == await surface.read_tool()(
            written
        )


class TestWrite:
    async def test_write_persists_at_the_path_the_agent_chose(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        written = await _write_concept(
            surface,
            description="Where the reader violates §11.",
            tags=["okf", "memory"],
        )
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert written == "projects/perdura/okf-gaps.md"
        assert record["path"] == "projects/perdura/okf-gaps.md"
        assert record["title"] == "Reader defects"
        assert record["type"] == MemoryConceptType.INSIGHT.value
        assert record["tags"] == ["okf", "memory"]
        assert set(record) == {*READ_CORE_MEMBERS, "tags", "generated"}
        document = surface.file_for(written).read_text(encoding="utf-8")
        assert "type: insight" in document
        assert "title: Reader defects" in document

    async def test_a_name_without_the_suffix_is_refused_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(MemoryNameMissingSuffix) as refusal:
            await _write_concept(surface, path="projects/new")

        assert refusal.value.name == "projects/new.md"
        assert expected_failure_sentence(refusal.value) is not None
        assert not surface.file_for("projects/new.md").exists()
        assert not (surface.root / "index.md").exists()

        with pytest.raises(MemoryNameMissingSuffix) as read_refusal:
            await surface.read_tool()("glossary")

        assert read_refusal.value.name == "glossary.md"

    async def test_write_records_the_writing_run_as_the_author(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        await _write_concept(surface)

        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert record["generated"] is not None
        assert (
            record["generated"]["by"] == f"process:context-{_CONTEXT_ID}/run-{_RUN_ID}"
        )

    async def test_a_run_cannot_make_the_author_claim_a_human(
        self, tmp_path: Path
    ) -> None:
        """A Run identifier cannot turn a process author into a human author."""

        surface = _surface(tmp_path, run_id=RunId("human:why"))
        await _write_concept(surface)

        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert record["generated"] is not None
        assert (
            record["generated"]["by"] == f"process:context-{_CONTEXT_ID}/run-human:why"
        )

    async def test_write_never_authors_a_verification(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)

        written = await _write_concept(surface)
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert set(record) == {*READ_CORE_MEMBERS, "generated"}
        assert yaml.safe_load(
            surface.file_for(written).read_text(encoding="utf-8").split("---")[1]
        ).keys() == {
            "type",
            "title",
            "description",
            "status",
            "generated",
        }

    async def test_write_accepts_plain_strings_for_type_and_status(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        tool = surface.write_tool()

        written = await tool(
            path="preferences.md",
            type="diary",
            title="Day one",
            content="Body",
            description="Use when a diary entry is due.",
            status="draft",
        )
        record = await surface.read_tool()("preferences.md")

        assert written == "preferences.md"
        assert record["type"] == "diary"
        assert record["status"] == MemoryStatus.DRAFT.value

    async def test_write_persists_sources_stated_as_mappings(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        await _write_concept(
            surface,
            sources=[
                {
                    "id": "origin",
                    "resource": "message:01J8XQ4M7B9K2VNPZR3TDYW6HC",
                    "title": "The request that established this",
                }
            ],
        )
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert len(record["sources"]) == 1
        assert record["sources"][0]["resource"] == "message:01J8XQ4M7B9K2VNPZR3TDYW6HC"
        assert record["sources"][0]["id"] == "origin"


class TestStaleAfterAdmitsTheInstantFamily:
    """`stale_after` is an instant; a bare date is the UTC start of its day."""

    _PLUS_EIGHT = timezone(timedelta(hours=8))

    @pytest.mark.parametrize(
        ("stale_after", "instant"),
        [
            ("2026-12-31", datetime(2026, 12, 31, tzinfo=UTC)),
            (date(2026, 12, 31), datetime(2026, 12, 31, tzinfo=UTC)),
            (
                "2026-12-31T23:30:00+08:00",
                datetime(2026, 12, 31, 15, 30, tzinfo=UTC),
            ),
            (
                datetime(2026, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=8))),
                datetime(2026, 12, 31, 15, 30, tzinfo=UTC),
            ),
            (
                datetime(2026, 12, 31, 12, 0, tzinfo=UTC).timestamp(),
                datetime(2026, 12, 31, 12, 0, tzinfo=UTC),
            ),
        ],
        ids=["date_string", "date", "offset_string", "aware_datetime", "epoch_in_utc"],
    )
    async def test_write_stores_the_instant_the_value_names(
        self, tmp_path: Path, stale_after: object, instant: datetime
    ) -> None:
        surface = _surface(tmp_path)

        written = await _write_concept(surface, stale_after=stale_after)
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        stored = yaml.safe_load(
            surface.file_for(written).read_text(encoding="utf-8").split("---")[1]
        )
        assert datetime.fromisoformat(str(record["stale_after"])) == instant
        # What the file states is an instant with an explicit offset.
        assert stored["stale_after"] == instant
        assert stored["stale_after"].utcoffset() is not None

    @pytest.mark.parametrize(
        "stale_after",
        ["2026-12-31T23:30:00", datetime(2026, 12, 31, 23, 30), "soon", True],
        ids=["naive_string", "naive_datetime", "garbage", "bool"],
    )
    async def test_a_naive_or_unrecognised_value_is_refused_naming_the_forms(
        self, tmp_path: Path, stale_after: object
    ) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError, match="UTC offset"):
            await _write_concept(surface, stale_after=stale_after)

        assert not surface.file_for("projects/perdura/okf-gaps").exists()


class TestWriteRefusals:
    async def test_a_blank_tag_is_refused_naming_its_position(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError):
            await _write_concept(surface, tags=["okf", "   "])

        assert not surface.file_for("projects/perdura/okf-gaps").exists()

    @pytest.mark.parametrize(
        "location",
        ["projects/index.md", "log.md"],
    )
    async def test_a_reserved_filename_is_never_a_write_target(
        self, tmp_path: Path, location: str
    ) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError):
            await _write_concept(surface, path=location)

        assert not surface.file_for(location).exists()

    async def test_a_type_perdura_does_not_define_is_refused(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        tool = surface.write_tool()

        with pytest.raises(ValueError):
            await tool(
                path="tables/customers.md",
                type="BigQuery Table",
                title="Customers",
                content="Body",
                description="Use when looking for customers.",
            )

    async def test_a_blank_title_is_refused(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError):
            await _write_concept(surface, title="  ")


class TestAnEmptyIndexReadsAsEmpty:
    """wiki.read of an index that is not on disk is an empty index.

    A missing document stays a missing concept. wiki.write still refuses an
    index path. A document write still keeps its row and a bare ancestor
    pointer.
    """

    async def test_an_empty_store_read_returns_an_empty_index_and_creates_no_file(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        record = await surface.read_tool()("index.md")

        assert record["path"] == "index.md"
        assert record["type"] == "index"
        assert record["title"] == ""
        assert record["content"] == ""
        assert set(record) == set(READ_CORE_MEMBERS)
        assert list(surface.root.iterdir()) == []

    async def test_a_directory_with_no_index_reads_as_an_empty_index(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        record = await surface.read_tool()("ops/")

        assert record["path"] == "ops/index.md"
        assert record["type"] == "index"
        assert record["title"] == ""
        assert record["content"] == ""
        assert list(surface.root.iterdir()) == []

    async def test_an_existing_index_is_the_file(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        text = "# Concepts\n\n* [Note](note.md)\n"
        (surface.root / "index.md").write_text(text, encoding="utf-8")

        record = await surface.read_tool()("index.md")

        assert record["path"] == "index.md"
        assert record["type"] == "index"
        assert record["title"] == ""
        assert record["content"] == text
        assert (surface.root / "index.md").read_text(encoding="utf-8") == text

    async def test_a_missing_document_is_still_no_concept(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(MemoryEntryNotFound) as missing:
            await surface.read_tool()("missing.md")

        assert not surface.file_for("missing.md").exists()
        # The Agent is pointed to where existing paths are, and never to the
        # store's own file location.
        sentence = missing.value.agent_sentence
        assert "missing.md" in sentence
        assert "wiki.search" in sentence
        assert ".py" not in sentence
        assert str(surface.root) not in sentence

    async def test_writing_an_index_path_is_still_refused(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError):
            await surface.write_tool()(
                path="index.md",
                type=MemoryConceptType.INSIGHT,
                title="Index",
                content="Body",
                description="Use when an index would be written.",
            )

        assert not (surface.root / "index.md").exists()

    async def test_writing_a_document_keeps_its_row_and_a_bare_ancestor_pointer(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        written = await _write_concept(
            surface,
            path="ops/deploy.md",
            title="Deploy window",
            description="Use when scheduling a release.",
        )
        own = (surface.root / "ops" / "index.md").read_text(encoding="utf-8")
        parent = (surface.root / "index.md").read_text(encoding="utf-8")

        assert written == "ops/deploy.md"
        assert own == (
            "* [Deploy window](deploy.md) - Use when scheduling a release.\n"
        )
        assert parent.splitlines()[-1] == "* [ops](ops/)"


class TestRegisteredMemorySurface:
    def test_registered_kernel_ops_are_write_read_and_search(self) -> None:
        registered = {registration.name for registration in MemoryDriver().ops()}
        observed = registered & (_REMAINING_KERNEL_OPS | _RETIRED_KERNEL_OPS)
        assert observed == _REMAINING_KERNEL_OPS

    def test_no_module_level_tool_deletes_or_mutates_a_concept(self) -> None:
        tool_names = sorted(
            member.contract.name
            for member in vars(memory_driver).values()
            if isinstance(member, type)
            and issubclass(member, Tool)
            and member is not Tool
        )

        assert tool_names == ["read", "search", "write"]
        assert not hasattr(memory_driver, "DeleteMemoryTool")
        assert not hasattr(memory_driver, "DiaryAppendMemoryTool")


class TestSearch:
    async def test_a_tag_filter_names_a_subtree(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        await _write_concept(
            surface, path="core.md", title="Core", tags=["project/perdura/core"]
        )
        await _write_concept(surface, path="other.md", title="Other", tags=["projectX"])

        hits = await surface.search_tool()("Core Other", tags=["project"])

        assert _hit_paths(hits) == ["core.md"]

    async def test_a_path_prefix_narrows_to_one_directory(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        await _write_concept(surface, path="projects/perdura/okf-gaps.md", title="Gaps")
        await _write_concept(surface, path="notes/okf-gaps.md", title="Gaps")

        hits = await surface.search_tool()(
            "Gaps", path_prefix="projects/", context=_CONTEXT
        )

        assert _hit_paths(hits) == ["projects/perdura/okf-gaps.md"]

    async def test_a_type_filter_narrows_to_that_type(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        tool = surface.write_tool()
        await tool(
            path="day-one.md",
            type="diary",
            title="Runtime day one",
            content="Body",
            description="Use when reading the runtime diary.",
        )
        await _write_concept(surface, path="runtime.md", title="Runtime overview")

        hits = await surface.search_tool()("runtime", type="diary")

        assert _hit_paths(hits) == ["day-one.md"]

    async def test_a_quantity_in_content_is_found_by_a_description_like_query(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        await _write_concept(
            surface,
            path="sqlite-bytes-per-step.md",
            title="SQLite bytes per step",
            content="IE is about 0.9MB per step in SQLite.",
            description="IE sqlite bytes per step",
        )

        hits = await surface.search_tool()("IE sqlite bytes per step")
        record = await surface.read_tool()("sqlite-bytes-per-step.md")

        assert _hit_paths(hits) == ["sqlite-bytes-per-step.md"]
        assert "0.9MB" in str(record["content"])

    async def test_search_returns_paths_in_rank_order(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        await _write_concept(surface, tags=["okf", "memory"])

        hits = await surface.search_tool()("Reader defects")

        assert _hit_paths(hits) == ["projects/perdura/okf-gaps.md"]
        assert all(isinstance(hit["path"], str) for hit in hits)
        assert all(str(hit["path"]).endswith(".md") for hit in hits)

    async def test_search_pages_with_limit_and_offset(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)
        for index in range(3):
            await _write_concept(
                surface,
                path=f"note-{index}.md",
                title=f"Reader defects {index}",
            )

        first = await surface.search_tool()("Reader defects", limit=1)
        second = await surface.search_tool()("Reader defects", limit=1, offset=1)

        assert len(first) == 1
        assert len(second) == 1
        assert first[0] != second[0]

    @pytest.mark.parametrize(
        ("parameter", "stated"),
        [
            ("limit", 0),
            ("limit", -3),
            ("offset", -1),
            ("limit", True),
            ("limit", "5"),
            ("offset", 1.5),
        ],
    )
    async def test_invalid_paging_is_refused_naming_the_parameter(
        self, tmp_path: Path, parameter: str, stated: object
    ) -> None:
        surface = _surface(tmp_path)
        await _write_concept(surface)

        with pytest.raises(MemoryPagingInvalid) as refusal:
            await surface.search_tool()("Reader defects", **{parameter: stated})

        assert isinstance(refusal.value, ValueError)
        assert refusal.value.parameter == parameter
        assert refusal.value.stated == stated
        assert type(refusal.value.stated) is type(stated)
        assert expected_failure_sentence(refusal.value) is not None

    async def test_a_valid_page_with_no_match_is_an_empty_list(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        await _write_concept(surface)

        unmatched = await surface.search_tool()("zygomorphic")
        past_the_end = await surface.search_tool()("Reader defects", offset=5)
        smallest_page = await surface.search_tool()("Reader defects", limit=1)

        assert unmatched == []
        assert past_the_end == []
        assert _hit_paths(smallest_page) == ["projects/perdura/okf-gaps.md"]


class TestReadReturnsTheDocumentedMembers:
    async def test_a_usage_window_is_read_under_the_members_its_shape_documents(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        surface.file_for("foreign/window").parent.mkdir(parents=True)
        surface.file_for("foreign/window").write_text(
            "---\n"
            "type: insight\n"
            "title: Window\n"
            "usage_window:\n"
            "  from: 2026-01-01\n"
            "  to: 2026-06-30\n"
            "---\n"
            "Body.\n",
            encoding="utf-8",
        )

        record = await surface.read_tool()("foreign/window.md")

        documented = {
            shape.name: tuple(field.name for field in shape.fields)
            for shape in get_module_shape_docs()
        }
        # A window a document states in calendar dates is read as instants.
        assert record["usage_window"] == {
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-06-30T00:00:00Z",
        }
        assert tuple(record["usage_window"]) == documented["MemoryUsageWindowDict"]
        assert set(record) == {*READ_CORE_MEMBERS, "usage_window"}
        assert set(record) <= set(documented["MemoryRecordDict"])


class TestOrdinaryFileIO:
    async def test_a_written_file_is_changed_and_deleted_by_pathlib(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        written = await _write_concept(surface, description="One line.", tags=["okf"])
        document = surface.file_for(written)
        rewritten = document.read_text(encoding="utf-8").replace(
            "title: Reader defects", "title: Reader defects, revised", 1
        )
        rewritten = rewritten.replace(
            "The reader requires six frontmatter keys.",
            "A wholly new body.",
            1,
        )
        document.write_text(rewritten, encoding="utf-8")
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert record["title"] == "Reader defects, revised"
        assert record["content"].strip() == "A wholly new body."
        assert record["description"] == "One line."
        assert record["tags"] == ["okf"]

        document.unlink()
        with pytest.raises(MemoryEntryNotFound):
            await surface.read_tool()("projects/perdura/okf-gaps.md")
        assert not surface.file_for("projects/perdura/okf-gaps").exists()

    async def test_a_legacy_document_is_rewritten_in_place(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        location = surface.file_for("legacy")
        location.parent.mkdir(parents=True, exist_ok=True)
        location.write_text(
            "---\ntype: insight\ntitle: Legacy\ntags:\n  - legacy\n---\n\nAn older note.\n",
            encoding="utf-8",
        )
        rewritten = location.read_text(encoding="utf-8").replace(
            "An older note.", "Rewritten body.", 1
        )
        location.write_text(rewritten, encoding="utf-8")

        record = await surface.read_tool()("legacy.md")
        assert record["description"] == ""
        assert record["tags"] == ["legacy"]
        assert record["content"].strip() == "Rewritten body."


class TestSameRunGrantSeed:
    async def test_write_registers_the_after_content_hash(self, tmp_path: Path) -> None:
        surface = _surface(tmp_path)

        written = await _write_concept(surface)
        document = surface.file_for(written)
        own_index = surface.root / "projects" / "perdura" / "index.md"
        parent_index = surface.root / "projects" / "index.md"
        root_index = surface.root / "index.md"

        assert written == "projects/perdura/okf-gaps.md"
        assert surface.ctx.grants == [
            (str(document), sha256_hex(document.read_text(encoding="utf-8"))),
            (
                str(own_index.resolve()),
                sha256_hex(own_index.read_text(encoding="utf-8")),
            ),
            (
                str(parent_index.resolve()),
                sha256_hex(parent_index.read_text(encoding="utf-8")),
            ),
            (
                str(root_index.resolve()),
                sha256_hex(root_index.read_text(encoding="utf-8")),
            ),
        ]


class TestNoMemoryRuntimeBound:
    """An unbound Context store refuses with the Context and Run identities."""

    async def test_search_refuses_naming_the_run_that_holds_no_runtime(self) -> None:
        driver = MemoryDriver()
        ctx = _SandboxCtx(
            driver,
            kernel_ctx=_KernelCtx(
                runtimes={_CONTEXT_ID: None}, run_id=RunId("run-without-memory")
            ),
        )
        set_sandbox_ctx(ctx)
        tool = SearchMemoryTool()
        tool.setup(ctx)

        with pytest.raises(MemoryBackendMissing):
            await tool(query="deploy checklist")

    async def test_write_refuses_naming_the_run_that_holds_no_runtime(self) -> None:
        driver = MemoryDriver()
        ctx = _SandboxCtx(
            driver,
            kernel_ctx=_KernelCtx(
                runtimes={_CONTEXT_ID: None}, run_id=RunId("run-without-memory")
            ),
        )
        set_sandbox_ctx(ctx)
        tool = WriteMemoryTool()
        tool.setup(ctx)

        with pytest.raises(MemoryBackendMissing):
            await tool(
                path="projects/perdura/okf-gaps.md",
                type=MemoryConceptType.INSIGHT,
                title="Reader defects",
                content="The reader requires six frontmatter keys.",
                description="Use when reading how the reader treats frontmatter.",
            )


class TestADescriptionIsRequiredOfWhatPerduraWrites:
    """A write's hook is stated or derived, and never blank."""

    async def test_a_write_without_a_scope_lands_in_the_workspace_store(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        call = surface.write_tool(None)
        await call(
            path="notes/owner.md",
            type="insight",
            title="Owner",
            content="Body.",
            description="Use when naming an owner.",
        )
        assert (other_root / "notes" / "owner.md").is_file()
        assert not surface.file_for("notes/owner.md").exists()

    async def test_a_write_that_states_only_content_derives_its_index_row(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        await surface.write_tool()(
            "notes/omitted.md", "# Quorum\n\nFive nodes make a quorum."
        )

        index = (surface.root / "notes" / "index.md").read_text(encoding="utf-8")
        assert "* [Quorum](omitted.md) - Five nodes make a quorum." in index

    @pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
    async def test_a_blank_description_writes_nothing_and_says_why(
        self, tmp_path: Path, blank: str
    ) -> None:
        surface = _surface(tmp_path)
        await _write_concept(
            surface, path="notes/kept.md", description="Use when kept."
        )
        index_path = surface.root / "notes" / "index.md"
        index_before = index_path.read_text(encoding="utf-8")

        with pytest.raises(MemoryDescriptionRequired) as refusal:
            await _write_concept(surface, path="notes/blank.md", description=blank)

        sentence = expected_failure_sentence(refusal.value)
        assert sentence is not None
        assert "condition under which" in sentence
        assert "nothing was written" in sentence
        assert not surface.file_for("notes/blank").exists()
        assert index_path.read_text(encoding="utf-8") == index_before
        written = await _write_concept(
            surface, path="notes/blank.md", description="Use when stated."
        )
        assert written == "notes/blank.md"

    async def test_a_stated_description_is_stored_without_its_surrounding_space(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        await _write_concept(surface, description="  Use when trimmed.  \n")
        record = await surface.read_tool()("projects/perdura/okf-gaps.md")

        assert record["description"] == "Use when trimmed."


def _two_store_surface(tmp_path: Path) -> tuple[_Surface, Path]:
    owner_root = tmp_path / "context-store"
    other_root = tmp_path / "other-context-store"
    owner_root.mkdir(parents=True)
    other_root.mkdir(parents=True)
    owner_store = AuthorizedMemoryStore(
        owner_root,
        implementations=builtin_implementations("llm-wiki"),
        context_id=_CONTEXT_ID,
    )
    other_store = AuthorizedMemoryStore(
        other_root,
        implementations=builtin_implementations("llm-wiki"),
        context_id=_OTHER_CONTEXT_ID,
    )
    ctx = _SandboxCtx(
        MemoryDriver(),
        kernel_ctx=_KernelCtx(
            runtimes={_CONTEXT_ID: owner_store, _OTHER_CONTEXT_ID: other_store},
            context_lineage=(_CONTEXT_ID, _OTHER_CONTEXT_ID),
            workspace_context_id=_OTHER_CONTEXT_ID,
        ),
    )
    set_sandbox_ctx(ctx)
    return _Surface(store=owner_store, ctx=ctx, root=owner_root), other_root


class TestEveryCallNamesItsOwner:
    """A call states its Context owner; neither store answers for the other."""

    async def test_a_write_lands_in_the_store_it_names_only(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)

        written = await _write_concept(
            surface, path="preferences/report-format.md", context=_OTHER_CONTEXT
        )

        assert written == "preferences/report-format.md"
        assert (other_root / "preferences" / "report-format.md").is_file()
        assert not surface.file_for("preferences/report-format.md").exists()
        with pytest.raises(MemoryEntryNotFound):
            await surface.read_tool()("preferences/report-format.md")

    async def test_a_shared_concept_names_the_context_and_run_that_wrote_it(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)

        await _write_concept(surface, path="preferences/cv.md", context=_OTHER_CONTEXT)
        record = await surface.read_tool(_OTHER_CONTEXT)("preferences/cv.md")

        generated = record["generated"]
        assert isinstance(generated, dict)
        assert generated["by"] == f"process:context-{_CONTEXT_ID}/run-{_RUN_ID}"

    async def test_an_unknown_scope_is_refused_before_anything_is_written(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        tool = WriteMemoryTool()
        tool.setup(surface.ctx)

        with pytest.raises(ValueError):
            await tool(
                path="notes/where.md",
                type="insight",
                title="Where",
                content="Body.",
                scope="user",
                description="Use when nowhere.",
            )

        assert surface.ctx.calls == []
        assert list(other_root.rglob("*.md")) == []
        assert list(surface.root.rglob("*.md")) == []

    async def test_a_search_without_store_ranks_both_and_returns_their_paths(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        await _write_concept(
            surface, path="notes/report-draft.md", title="Report draft"
        )
        await _write_concept(
            surface,
            path="preferences/report-format.md",
            title="Report format",
            context=_OTHER_CONTEXT,
        )

        hits = await surface.search_tool()("report")
        other_only = await surface.search_tool()("report", context=_OTHER_CONTEXT)

        assert {(hit["context_id"], hit["path"]) for hit in hits} == {
            ("personal", "notes/report-draft.md"),
            ("research", "preferences/report-format.md"),
        }
        assert _hit_paths(other_only) == ["preferences/report-format.md"]

    async def test_unlinking_one_store_leaves_the_other(self, tmp_path: Path) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        await _write_concept(surface, path="shared/name.md", title="Owner copy")
        await _write_concept(
            surface,
            path="shared/name.md",
            title="Other owner copy",
            context=_OTHER_CONTEXT,
        )
        other_file = (other_root / "shared" / "name.md").resolve()

        other_file.unlink()

        assert not other_file.exists()
        owner_record = await surface.read_tool()("shared/name.md")
        assert owner_record["title"] == "Owner copy"


class TestASearchHitIsReadWithoutNamingItsStore:
    async def test_a_hit_from_either_store_reads_as_its_owned_read(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        await _write_concept(
            surface, path="notes/report-draft.md", title="Report draft"
        )
        await _write_concept(
            surface,
            path="preferences/report-format.md",
            title="Report format",
            context=_OTHER_CONTEXT,
        )
        scoped = {
            _CONTEXT_ID: await surface.read_tool()("notes/report-draft.md"),
            _OTHER_CONTEXT_ID: await surface.read_tool(_OTHER_CONTEXT)(
                "preferences/report-format.md"
            ),
        }

        hits = await surface.search_tool()("report")
        read_as_hits = [await surface.read_hit_tool()(hit) for hit in hits]
        read_as_paths = [
            await surface.read_hit_tool()(
                hit["path"],
                context=AgentHandle(context_id=ContextId(str(hit["context_id"]))),
            )
            for hit in hits
        ]
        read_as_strings = [
            await surface.read_hit_tool()(
                str(hit["path"]),
                context=AgentHandle(context_id=ContextId(str(hit["context_id"]))),
            )
            for hit in hits
        ]

        assert len(hits) == 2
        assert read_as_hits == read_as_paths
        assert read_as_paths == read_as_strings
        assert [record["title"] for record in read_as_hits] == [
            hit["title"] for hit in hits
        ]
        assert sorted(read_as_paths, key=lambda record: str(record["path"])) == sorted(
            scoped.values(), key=lambda record: str(record["path"])
        )

    async def test_the_path_a_write_returned_is_read_the_same_way(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        await _write_concept(surface, path="preferences/cv.md", context=_OTHER_CONTEXT)
        held = other_root / "preferences" / "cv.md"

        record = await surface.read_hit_tool()(held)

        assert record == await surface.read_tool(_OTHER_CONTEXT)("preferences/cv.md")
        assert await surface.read_tool(_OTHER_CONTEXT)(held) == record

    async def test_an_owner_that_names_the_other_store_is_refused_naming_both(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        written = await _write_concept(surface, path="notes/own.md")
        held = surface.file_for(written)

        with pytest.raises(MemoryOwnerMismatch) as refusal:
            await surface.read_tool(_OTHER_CONTEXT)(held)

        assert refusal.value.stated == _OTHER_CONTEXT_ID
        assert refusal.value.holding == _CONTEXT_ID
        assert refusal.value.path == str(held)
        assert expected_failure_sentence(refusal.value) is not None

    @pytest.mark.parametrize("stated", [None, _CONTEXT])
    async def test_a_path_under_no_store_is_refused_naming_the_path(
        self, tmp_path: Path, stated: AgentHandle | None
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        outside = tmp_path / "elsewhere" / "note.md"
        outside.parent.mkdir()
        outside.write_text("---\ntype: insight\n---\nBody.\n", encoding="utf-8")

        with pytest.raises(MemoryPathOutsideStores) as refusal:
            await surface.read_hit_tool()(outside, context=stated)

        assert refusal.value.path == str(outside)
        assert refusal.value.offered == ("personal", "research")
        assert expected_failure_sentence(refusal.value) is not None

    async def test_a_path_under_a_store_this_run_does_not_offer_is_refused(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        await _write_concept(surface, path="preferences/cv.md", context=_OTHER_CONTEXT)
        held = _other_root / "preferences" / "cv.md"
        owner_only = ReadMemoryTool()
        owner_only.setup(
            _SandboxCtx(
                MemoryDriver(),
                kernel_ctx=_KernelCtx(runtimes={_CONTEXT_ID: surface.store}),
            )
        )

        with pytest.raises(MemoryPathOutsideStores) as refusal:
            await owner_only(held)

        assert refusal.value.offered == ("personal",)

    async def test_a_memory_path_without_a_store_is_still_refused(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        await _write_concept(surface, path="notes/own.md")

        with pytest.raises(MemoryOwnerUnknown) as refusal:
            await surface.read_hit_tool()("notes/own.md")

        assert refusal.value.offered == ("personal", "research")

    async def test_an_absent_file_under_a_store_is_a_missing_concept(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)

        with pytest.raises(MemoryEntryNotFound):
            await surface.read_hit_tool()(surface.file_for("notes/gone"))


class TestAStorePathAddressesItsConceptInEveryCall:
    async def test_a_write_to_a_hit_rewrites_that_concept_and_no_other_file(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        written = await _write_concept(surface, path="notes/own.md", title="Own")
        files_before = sorted(surface.root.rglob("*"))

        rewritten = await _write_concept(
            surface, path=written, title="Own, revised", content="A new body."
        )
        as_file = await _write_concept(
            surface,
            path=surface.file_for(written),
            title="Own, revised",
            content="A new body.",
        )

        record = await surface.read_tool()("notes/own.md")
        assert rewritten == written
        assert as_file == written
        assert record["title"] == "Own, revised"
        assert record["content"] == "A new body."
        assert sorted(surface.root.rglob("*")) == files_before

    async def test_a_write_to_a_path_in_the_other_store_is_refused_naming_both(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        written = await _write_concept(surface, path="notes/own.md")
        held = surface.file_for(written)
        bytes_before = held.read_bytes()

        with pytest.raises(MemoryOwnerMismatch) as refusal:
            await _write_concept(surface, path=held, context=_OTHER_CONTEXT)

        assert refusal.value.stated == _OTHER_CONTEXT_ID
        assert refusal.value.holding == _CONTEXT_ID
        assert held.read_bytes() == bytes_before

    @pytest.mark.parametrize("location", ["elsewhere/note.md", "context-store"])
    async def test_a_write_to_a_path_that_names_no_concept_writes_nothing(
        self, tmp_path: Path, location: str
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        target = tmp_path / location
        files_before = sorted(tmp_path.rglob("*"))

        with pytest.raises(MemoryPathOutsideStores) as refusal:
            await _write_concept(surface, path=target)

        assert refusal.value.path == str(target)
        assert sorted(tmp_path.rglob("*")) == files_before
        assert list(other_root.rglob("*.md")) == []

    @pytest.mark.parametrize("stated", [123, 4.5, None, ("notes", "own")])
    async def test_a_path_that_is_neither_text_nor_a_path_is_refused_by_every_call(
        self, tmp_path: Path, stated: object
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        files_before = sorted(tmp_path.rglob("*"))

        with pytest.raises(TypeError):
            await _write_concept(surface, path=stated)
        with pytest.raises(TypeError):
            await surface.read_hit_tool()(stated)
        if stated is not None:
            with pytest.raises(TypeError):
                await surface.search_tool()("Reader", path_prefix=stated)

        assert sorted(tmp_path.rglob("*")) == files_before

    async def test_a_store_directory_as_prefix_searches_that_store_under_it(
        self, tmp_path: Path
    ) -> None:
        surface, other_root = _two_store_surface(tmp_path)
        inside = await _write_concept(surface, path="notes/report-draft.md")
        await _write_concept(surface, path="other/report-plan.md")
        other_hit = await _write_concept(
            surface, path="notes/report-format.md", context=_OTHER_CONTEXT
        )
        search = surface.search_tool()
        notes_dir = surface.file_for(inside).parent

        by_path = await search("Reader defects", path_prefix=notes_dir)
        by_string = await search("Reader defects", path_prefix=str(notes_dir))
        by_memory_path = await search(
            "Reader defects", path_prefix="notes/", context=_CONTEXT
        )
        whole_owner_store = await search("Reader defects", context=_CONTEXT)
        other_directory = await search(
            "Reader defects", path_prefix=other_root / "notes"
        )

        assert _hit_paths(by_path) == [inside]
        assert by_string == by_path
        assert by_memory_path == by_path
        assert {hit["path"] for hit in whole_owner_store} == {
            inside,
            "other/report-plan.md",
        }
        assert [(hit["context_id"], hit["path"]) for hit in other_directory] == [
            ("research", other_hit)
        ]

    async def test_a_prefix_outside_every_store_or_under_the_other_owner_is_refused(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        inside = await _write_concept(surface, path="notes/report-draft.md")
        search = surface.search_tool()

        with pytest.raises(MemoryPathOutsideStores) as outside:
            await search("Reader defects", path_prefix=tmp_path / "elsewhere")
        with pytest.raises(MemoryOwnerMismatch) as mismatch:
            await search(
                "Reader defects",
                path_prefix=surface.file_for(inside).parent,
                context=_OTHER_CONTEXT,
            )

        assert outside.value.path == str(tmp_path / "elsewhere")
        assert mismatch.value.holding == _CONTEXT_ID
        assert mismatch.value.stated == _OTHER_CONTEXT_ID


class TestASearchHitStatesWhatMatched:
    async def test_a_hit_carries_its_path_store_title_and_matched_lines(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        await _write_concept(
            surface,
            path="notes/quorum.md",
            title="Cluster sizing",
            content="Intro line.\n\n  Quorum is five nodes.  \nUnrelated.\nA QUORUM votes.",
        )

        hits = await surface.search_tool()("quorum")

        documented = {
            shape.name: tuple(field.name for field in shape.fields)
            for shape in get_module_shape_docs()
        }
        assert hits == [
            {
                "path": "notes/quorum.md",
                "context_id": "personal",
                "title": "Cluster sizing",
                "excerpt": "Quorum is five nodes.\nA QUORUM votes.",
            }
        ]
        assert tuple(hits[0]) == documented["MemorySearchHitDict"]

    async def test_a_match_outside_the_body_has_an_empty_excerpt(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        await _write_concept(
            surface,
            path="preferences/format.md",
            title="Quorum preference",
            content="The body never says the word.",
            context=_OTHER_CONTEXT,
        )

        hits = await surface.search_tool()("quorum")

        assert [(hit["context_id"], hit["title"], hit["excerpt"]) for hit in hits] == [
            ("research", "Quorum preference", "")
        ]

    async def test_an_excerpt_is_cut_at_the_one_bound_with_the_cut_mark(
        self, tmp_path: Path
    ) -> None:
        surface, _other_root = _two_store_surface(tmp_path)
        long_line = "quorum " + "x" * (MEMORY_SEARCH_EXCERPT_CHARS * 3)
        await _write_concept(surface, path="notes/long.md", content=long_line)
        await _write_concept(surface, path="notes/short.md", content="quorum is five")

        by_path = {
            str(hit["path"]): str(hit["excerpt"])
            for hit in await surface.search_tool()("quorum", limit=5)
        }

        cut = by_path["notes/long.md"]
        whole = by_path["notes/short.md"]
        assert cut == clip_cell(long_line, MEMORY_SEARCH_EXCERPT_CHARS)
        assert whole == "quorum is five"


class TestAReadStatesTheMembersTheDocumentSets:
    async def test_a_document_that_sets_every_member_reads_them_all(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        surface.file_for("foreign/full").parent.mkdir(parents=True)
        surface.file_for("foreign/full").write_text(
            "---\n"
            "type: Metric\n"
            "title: Revenue\n"
            "description: Quarterly revenue.\n"
            "resource: https://example.test/revenue\n"
            "tags: [finance]\n"
            "status: draft\n"
            "stale_after: 2026-09-23T10:30:00Z\n"
            "generated: { by: reference_agent/v1 }\n"
            "verified: { by: 'human:ahormati', at: 2026-06-25T09:00:00Z }\n"
            "usage_window: { from: 2026-06-01T00:00:00Z, to: 2026-06-30T12:00:00Z }\n"
            "sources:\n"
            "  - resource: https://example.test/ledger\n"
            "    last_modified: 2026-05-30T08:00:00+09:00\n"
            "    usage_window: { from: 2026-05-01T00:00:00Z, to: 2026-05-31T00:00:00Z }\n"
            "    reviewer: finance\n"
            "owner: treasury\n"
            "---\n"
            "Body.\n",
            encoding="utf-8",
        )

        record = await surface.read_tool()("foreign/full.md")

        documented = {
            shape.name: {field.name: field.required for field in shape.fields}
            for shape in get_module_shape_docs()
        }
        assert set(record) == set(documented["MemoryRecordDict"])
        assert {
            member
            for member, required in documented["MemoryRecordDict"].items()
            if required
        } == set(READ_CORE_MEMBERS)
        assert record["status"] == "draft"
        assert record["stale_after"] == "2026-09-23T10:30:00Z"
        assert record["generated"] == {"by": "reference_agent/v1"}
        assert record["verified"] == [
            {"by": "human:ahormati", "at": "2026-06-25T09:00:00Z"}
        ]
        assert record["usage_window"] == {
            "from": "2026-06-01T00:00:00Z",
            "to": "2026-06-30T12:00:00Z",
        }
        assert record["sources"] == [
            {
                "resource": "https://example.test/ledger",
                "last_modified": "2026-05-30T08:00:00+09:00",
                "usage_window": {
                    "from": "2026-05-01T00:00:00Z",
                    "to": "2026-05-31T00:00:00Z",
                },
                "reviewer": "finance",
            }
        ]
        assert record["extensions"] == {"owner": "treasury"}

    async def test_a_document_that_sets_only_its_type_reads_the_core_members(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)
        surface.file_for("foreign/bare").parent.mkdir(parents=True)
        surface.file_for("foreign/bare").write_text(
            "---\ntype: Reference\nstatus: stable\ntags: []\n---\nBody.\n",
            encoding="utf-8",
        )

        record = await surface.read_tool()("foreign/bare.md")

        assert record == {
            "path": "foreign/bare.md",
            "type": "Reference",
            "title": "bare",
            "content": "Body.",
            "description": "",
        }

    async def test_a_written_source_states_only_members_the_format_defines(
        self, tmp_path: Path
    ) -> None:
        surface = _surface(tmp_path)

        with pytest.raises(ValueError) as refusal:
            await _write_concept(
                surface, sources=[{"resource": "https://example.test", "reviewer": "x"}]
            )

        assert isinstance(refusal.value, OperationRefused)
        assert refusal.value.details["undefined"] == ["reviewer"]
        assert not surface.file_for("projects/perdura/okf-gaps").exists()
