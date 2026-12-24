"""Three memory tools operate on explicitly authorized Context-owned documents."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path, PurePath
from typing import Protocol, TypedDict, runtime_checkable

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.scope_write import ScopeArgument, ScopeJudgement
from perdura.abi.execution.syscall import (
    OperationFailed,
    OperationTimedOut,
    SyscallErrorCategory,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.memory_path import (
    MemoryOwnerRequired,
    MemoryPathKind,
    admit_memory_path,
)
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFileEvidence,
    MemoryPermissionRuntime,
    MemoryRuntime,
)
from perdura.abi.plugin.memory_records import (
    MemoryActorEvent,
    MemoryConceptType,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
    MemorySource,
    MemoryStatus,
    instant_text,
    memory_excerpt,
)
from perdura.abi.plugin.permission import (
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.abi.temporal import admit_instant_datetime
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.gist import cut
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.results import KernelError
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    inline_shape_parameter_text,
)
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolGist,
    ToolTier,
)
from perdura.plugins.builtin.llm_wiki.docs import get_module_shape_docs
from perdura.plugins.builtin.llm_wiki.format import (
    directory_of,
    index_name_for,
)
from perdura.plugins.builtin.llm_wiki.models import READ_CORE_MEMBERS, WikiSearchHit
from perdura.plugins.builtin.llm_wiki.store import UnreadableMemoryDocument
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import ContextId, OperationId
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)
_SOURCES_ADAPTER = TypeAdapter(tuple[MemorySource, ...])
_FOLLOWABLE_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

_CONCEPT_TYPE_MEMBERS = tuple(member.value for member in MemoryConceptType)
_STATUS_MEMBERS = tuple(member.value for member in MemoryStatus)
_RENDERED_STORES = "AgentHandle"


class MemoryScope(StrEnum):
    """Which of the two memory stores a write goes to."""

    WORKSPACE = "workspace"
    PERSONAL = "personal"


_RENDERED_SCOPES = (
    "Literal[" + ", ".join(f"'{member.value}'" for member in MemoryScope) + "]"
)


def _scoped_store(stated: object, ctx: StepKernelCtx) -> ContextId:
    """The store a write's scope names.

    The workspace store is the memory of the workspace root, which Personal
    is for itself; the personal store is the Personal Context's.
    """

    try:
        scope = MemoryScope(str(stated))
    except ValueError as error:
        raise ValueError(
            f"wiki.write scope is 'workspace' or 'personal'; scope={stated!r}"
        ) from error
    # The lineage is root first, so its first Context is Personal; the
    # workspace is the Context that recorded itself one.
    if scope is MemoryScope.PERSONAL or ctx.workspace_context_id is None:
        return ctx.context_lineage[0]
    return ctx.workspace_context_id


_RENDERED_CONCEPT_TYPES = (
    "Literal[" + ", ".join(f"'{member}'" for member in _CONCEPT_TYPE_MEMBERS) + "]"
)
_RENDERED_STATUSES = (
    "Literal[" + ", ".join(f"'{member}'" for member in _STATUS_MEMBERS) + "]"
)


def _memory_shape(name: str) -> ShapeDoc:
    """Resolve one module-owned public memory shape by name.

    The wiki module's ShapeDocs are the single authority for field
    descriptions, and the registered signature keeps that structural field
    list visible for immediate Agent use.
    """

    for shape in get_module_shape_docs():
        if shape.name == name:
            return shape
    raise ValueError(
        f"memory_driver.py: no module shape doc named {name!r}; "
        f"declared={sorted(shape.name for shape in get_module_shape_docs())!r}"
    )


_MEMORY_SOURCE_TYPE = inline_shape_parameter_text(_memory_shape("MemorySourceDict"))


class MemoryBackendMissing(KernelError):
    """Memory operation requires one active memory runtime but none is wired.

    Expected: the Agent is told the wiki is not available to this Task and
    that nothing was read or written; it is a setup fact to report.
    """

    def __init__(self, message: str, *, store: str = "available") -> None:
        self.store = store
        super().__init__(message)

    @property
    def agent_sentence(self) -> str:
        return (
            f"The {self.store} memory store has no active memory plugin, so nothing "
            "was read or written. Ask the user to enable a memory plugin for "
            "that store, or use wiki.search to find documents in another "
            "available store."
        )


class MemoryOwnerUnknown(KernelError, ValueError):
    """A memory call named a store this run does not offer.

    Expected: the Agent is told the stores there are, which are the instance
    store's only when this run binds it, and nothing was read or written.
    """

    def __init__(
        self, *, operation: str, stated: object, offered: tuple[str, ...]
    ) -> None:
        self.offered = offered
        self.stated = stated
        super().__init__(
            f"memory_driver.py:{operation}: scope must be one of "
            f"{list(offered)!r}; nothing was read or written; "
            f"actual={stated!r}"
        )

    @property
    def agent_sentence(self) -> str:
        if self.stated is None:
            return (
                "No memory store was selected for this relative path; nothing was "
                "read or written. Pass context=<AgentHandle> to wiki.read, pass a "
                "wiki.search hit unchanged, or use an absolute document or directory "
                "Path from the Memory Index. wiki.write defaults to the workspace "
                "store; wiki.search without context searches all available stores."
            )
        return (
            "The requested Agent's memory store is unavailable; nothing was read "
            "or written. Use a wiki.search hit or an absolute Path from the Memory "
            "Index to select an available store. If this Agent's store is needed, "
            "ask the user to enable its memory plugin."
        )


class MemoryIndexNotWritten(KernelError, ValueError):
    """wiki.write named a directory index, which it never writes.

    Expected: the Agent is told that wiki.write keeps index rows itself and
    that nothing was written.
    """

    def __init__(self, *, path: str) -> None:
        self.path = path
        super().__init__(
            "memory_driver.py:memory.write_entry: an index is a file the Agent "
            f"writes; path={path!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            f"{self.path} is a directory index, which wiki.write does not write: "
            "it keeps each written concept's row there itself. Write the concept "
            "at its own path, such as <directory>/<name>.md; nothing was written."
        )


class MemoryDocumentUnreadable(KernelError, ValueError):
    """A markdown file exists in the store but cannot be read as a document.

    Expected: the Agent is told the name and the parser's reason, and nothing
    else is returned.
    """

    def __init__(self, *, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(
            "memory_driver.py:memory.read_entry: the document cannot be read; "
            f"path={path!r} reason={reason!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return f"{self.path} cannot be read: {self.reason}."


class MemoryDescriptionRequired(KernelError, ValueError):
    """A write or an update stated a description that says nothing.

    Expected: the Agent is told what a description is for and that nothing
    changed. Only what perdura writes is held to this; a document
    written elsewhere without a description is still read, indexed and searched.
    """

    def __init__(self, *, operation: str, path: str, wrote_nothing: bool) -> None:
        self._effect = (
            "nothing was written" if wrote_nothing else "the concept is unchanged"
        )
        super().__init__(
            f"memory_driver.py:{operation}: description must state the condition "
            f"under which the concept applies and is blank; path={path!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            "A description states, in one line, the condition under which this "
            "concept applies -- the directory's index.md shows it beside the "
            "title and it is what tells a reader whether to open the concept -- "
            "so state one; "
            f"{self._effect}."
        )


class MemoryEntryNotFound(KernelError, LookupError):
    """The Agent named a concept the memory store does not hold.

    Rewording the store's message must not reclassify the failure: naming an
    absent concept stays a lookup miss for every in-process caller that already
    handles one. Expected: the Agent is told where the paths that exist are.
    """

    def __init__(self, *, operation: str, path: str) -> None:
        self.path = path
        super().__init__(
            f"memory_driver.py:{operation}: no concept exists at this path; "
            f"path={path!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            f"No document {self.path!r} in the selected memory store. "
            "wiki.search or the Memory Index lists what exists."
        )


_PAGING_MINIMUM = {"limit": 1, "offset": 0}
_PAGING_MEANING = {
    "limit": "limit is how many hits one page holds and is a positive integer",
    "offset": (
        "offset is how many ranked hits a page skips and is zero or a positive integer"
    ),
}


class MemoryPagingInvalid(KernelError, ValueError):
    """A search stated a page no ranked list has.

    Expected: the Agent is told what the parameter counts and that nothing was
    searched. An empty list is left to mean one thing: a valid page
    of a query that matched nothing.
    """

    def __init__(self, *, operation: str, parameter: str, stated: object) -> None:
        self.parameter = parameter
        self.stated = stated
        super().__init__(
            f"memory_driver.py:{operation}: {parameter} must be an integer of at "
            f"least {_PAGING_MINIMUM[parameter]}; nothing was searched; "
            f"actual={stated!r} actual_type={_type_name(stated)!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return f"{_PAGING_MEANING[self.parameter]}; nothing was searched."


def _require_text(value: object, *, field_name: str, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OperationRefused(
            f"{operation}: {field_name} is required and must be a non-empty string.",
            details={"field": field_name, "actual_type": type(value).__name__},
        )
    return value.strip()


def _stated_description(
    value: object, *, operation: str, path: str, wrote_nothing: bool
) -> str:
    """The description a write or update states, refusing one that is blank."""

    text = _optional_text(value, field_name="description", operation=operation).strip()
    if not text:
        raise MemoryDescriptionRequired(
            operation=operation, path=path, wrote_nothing=wrote_nothing
        )
    return text


def _paging_count(
    value: object,
    *,
    parameter: str,
    operation: str,
    fallback: int,
) -> int:
    """One stated paging value, refused unless a ranked list can be cut by it."""

    if value is None:
        return fallback
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < _PAGING_MINIMUM[parameter]
    ):
        raise MemoryPagingInvalid(
            operation=operation, parameter=parameter, stated=value
        )
    return value


def _optional_text(value: object, *, field_name: str, operation: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise OperationRefused(
            f"{operation}: {field_name} must be a string.",
            details={"field": field_name, "actual_type": type(value).__name__},
        )
    return value


def _validated_concept_resource(
    value: object,
    *,
    operation: str,
    path: str,
    ctx: StepKernelCtx,
) -> str:
    """The asset a concept describes: empty, a URI, or a followable file.

    `sources[].resource` may name `message:<id>`; the concept's own `resource`
    may not point at a vanished workspace file and then claim it is followable.
    """

    resource = _optional_text(value, field_name="resource", operation=operation).strip()
    if not resource:
        return ""
    if _FOLLOWABLE_URI_RE.match(resource) is not None:
        return resource
    candidate = Path(resource)
    if not candidate.is_absolute():
        workdir = getattr(ctx, "workdir", None)
        if workdir is not None:
            candidate = Path(workdir) / resource
    if candidate.is_file():
        return resource
    raise OperationRefused(
        f"{operation}: resource must name a workspace file that exists or a URL.",
        details={"path": path, "resource": resource},
    )


def _validated_tags(
    value: object,
    *,
    operation: str,
    path: str,
) -> tuple[str, ...]:
    """Every tag perdura writes, refusing a blank one by the position it arrived at.

    Producer-strict only: the same value read out of a mounted document is
    preserved, because refusing a bundle over a blank tag is one of the
    refusals OKF §11 forbids.
    """

    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        raise OperationRefused(
            f"{operation}: tags must be a list of strings.",
            details={"path": path, "actual_type": type(value).__name__},
        )
    tags: list[str] = []
    for position, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise OperationRefused(
                f"{operation}: every tag must be a non-empty string.",
                details={"path": path, "position": position},
            )
        tags.append(item)
    return tuple(tags)


def _validated_member[Member: StrEnum](
    vocabulary: type[Member],
    value: object,
    *,
    parameter: str,
    operation: str,
    path: str,
) -> Member:
    """A value perdura writes from a vocabulary perdura defines.

    Reading accepts any value at all; only production is closed.
    """

    try:
        return vocabulary(str(value).strip())
    except ValueError as error:
        raise OperationRefused(
            f"{operation}: {parameter} must be one of {', '.join(vocabulary)}.",
            details={"path": path, "actual": str(value)},
        ) from error


def _validated_stale_after(
    value: object,
    *,
    operation: str,
    path: str,
) -> datetime | None:
    """The instant the sandbox edge wrote for `stale_after`, or none."""

    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise OperationRefused(
            f"{operation}: stale_after must be an ISO 8601 instant or absent.",
            details={"path": path, "actual_type": type(value).__name__},
        )
    return admit_instant_datetime(value, parameter="stale_after")


def _validated_sources(
    value: object,
    *,
    operation: str,
    path: str,
) -> tuple[MemorySource, ...]:
    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        raise OperationRefused(
            f"{operation}: sources must be a list of source entries.",
            details={"path": path, "actual_type": type(value).__name__},
        )
    # A document another producer wrote may extend an entry; what perdura
    # writes states only the members the format defines.
    for position, entry in enumerate(value):
        undefined = (
            sorted(
                str(member)
                for member in entry
                if member not in MemorySource.model_fields
            )
            if isinstance(entry, Mapping)
            else []
        )
        if undefined:
            raise OperationRefused(
                f"{operation}: a sources entry states members the format does "
                "not define; use only "
                f"{', '.join(MemorySource.model_fields)}.",
                details={
                    "path": path,
                    "position": position,
                    "undefined": list(undefined),
                },
            )
    return _SOURCES_ADAPTER.validate_python(list(value))


def _require_store(
    value: object, *, operation: str, offered: tuple[ContextId, ...]
) -> ContextId:
    """The store a call states; a search and a read of a Path may state none."""

    for store in offered:
        if value == str(store):
            return store
    raise MemoryOwnerUnknown(
        operation=operation,
        stated=value,
        offered=tuple(str(store) for store in offered),
    )


def _run_actor(ctx: StepKernelCtx) -> MemoryActorEvent:
    """The author every concept perdura writes records: the Task that wrote it.

    An instance concept is read by every Job, so it also names the Job.
    """

    by = (
        f"process:{require_run_owned_operations(ctx).code_author()}"
        if ctx.run_id is None
        else f"process:context-{ctx.context_id}/run-{ctx.run_id}"
    )
    return MemoryActorEvent(by=by, at=datetime.now(UTC))


def _data_from_record(record: MemoryRecord) -> JsonObject:
    """One concept as `wiki.read` returns it: the members the document sets.

    The single Agent-facing projection of a record. The core members are
    always stated; every other member is stated only when the document sets it
    to something, so an absent member means the document does not carry it. A
    status the format's default already states is not repeated, as the Memory
    Index shows no marker for it. The record itself is untouched.
    """

    stated = record.model_dump(mode="json", exclude_none=True)
    stated["path"] = record.path
    if record.status is MemoryStatus.STABLE:
        del stated["status"]
    return _JSON_OBJECT_ADAPTER.validate_python(
        {
            member: value
            for member, value in stated.items()
            if member in READ_CORE_MEMBERS or not _is_unset(value)
        }
    )


def _is_unset(value: object) -> bool:
    """Whether a serialized member holds nothing: empty text, list or mapping."""

    return isinstance(value, str | list | dict) and not value


def _read_value(value: object, *, operation: str) -> dict[str, object]:
    """The kernel's read result, checked to be one concept before it is returned."""

    if not isinstance(value, dict):
        raise RuntimeError(
            f"memory_driver.py:{operation}: expected one concept mapping from "
            f"the memory driver; actual_type={type(value).__name__!r}"
        )
    MemoryRecord.model_validate(value)
    return {str(member): stated for member, stated in value.items()}


def _written_record(
    entry: Mapping[str, object],
    *,
    path: str,
    ctx: StepKernelCtx,
    operation: str,
) -> MemoryRecord:
    """One concept as the Agent stated it, plus the author perdura knows."""

    content = _optional_text(
        entry.get("content"), field_name="content", operation=operation
    )
    return MemoryRecord(
        path=path,
        type=_validated_member(
            MemoryConceptType,
            entry.get("type"),
            parameter="type",
            operation=operation,
            path=path,
        ).value,
        title=_require_text(
            entry.get("title"), field_name="title", operation=operation
        ),
        content=content,
        description=_stated_description(
            entry.get("description"),
            operation=operation,
            path=path,
            wrote_nothing=True,
        ),
        resource=_validated_concept_resource(
            entry.get("resource"),
            operation=operation,
            path=path,
            ctx=ctx,
        ),
        tags=_validated_tags(entry.get("tags"), operation=operation, path=path),
        sources=_validated_sources(
            entry.get("sources"), operation=operation, path=path
        ),
        status=_validated_member(
            MemoryStatus,
            entry.get("status", MemoryStatus.STABLE.value),
            parameter="status",
            operation=operation,
            path=path,
        ),
        stale_after=_validated_stale_after(
            entry.get("stale_after"), operation=operation, path=path
        ),
        generated=_run_actor(ctx),
    )


def _type_name(value: object) -> str:
    """The runtime type name of a value, for a located boundary message."""

    return value.__class__.__name__


def stale_after_wire(value: object) -> str | None:
    """The instant an Agent-written ``stale_after`` names, as its wire string.

    The Agent may write any instant `perdura.abi.temporal` admits, or a
    calendar date, which is the start of that day in UTC; the sandbox edge
    converts before the value is placed in a kernel payload, and the memory
    driver validates the wire string it gets.
    """

    if value is None:
        return None
    return instant_text(admit_instant_datetime(value, parameter="stale_after"))


class _WrittenFile(TypedDict):
    path: str
    sha256: str
    content_bytes: int


class _WrittenDocument(TypedDict):
    """What `memory.write_entry` answers, which the grounded write gate reads too."""

    path: str
    document_file: str
    sha256: str
    content_bytes: int
    index_files: list[_WrittenFile]


_WRITTEN_ADAPTER = TypeAdapter(_WrittenDocument)


async def _written_file(runtime: _BoundMemory, name: str) -> _WrittenFile:
    """Absolute path and after-content hash of one Host kernel write."""

    text = await runtime.read_evidence(name)
    return {
        "path": str((runtime.root / name).resolve()),
        "sha256": sha256_hex(text),
        "content_bytes": len(text.encode("utf-8")),
    }


def stated_path(value: object, *, parameter: str, operation: str) -> tuple[str, bool]:
    """The string a wiki call's path argument crosses to the kernel as.

    A Path is its own string and is marked as a file so a rooted Host path is
    not read as a link target. Anything that is neither text nor a path is
    refused here, in the sandbox, because the kernel crossing would turn it
    into its repr and a write would take that for a file name.
    """

    if isinstance(value, str):
        return value, False
    if isinstance(value, PurePath):
        return str(value), True
    raise TypeError(f"{operation}: {parameter} must be a str or a Path.")


def _source_payload(source: MemorySource | JsonObject) -> JsonValue:
    if isinstance(source, MemorySource):
        return source.model_dump(mode="json", exclude_none=True)
    return dict(source)


# A derived title or description is one index row, so it is bounded.
_DERIVED_TITLE_CHARS = 80
_DERIVED_DESCRIPTION_CHARS = 160


def _title_and_description(content: str, *, stem: str) -> tuple[str, str]:
    """What an index row says when a write states neither.

    The title is the first heading, else the first line of text; the
    description is the first line under no heading, else the title.
    """

    lines = [line.strip() for line in content.splitlines() if line.strip()]
    heading = next((line.lstrip("# ") for line in lines if line.startswith("#")), "")
    text = next((line.lstrip("-*> ") for line in lines if not line.startswith("#")), "")
    title = heading or text or stem
    return (
        cut(title, _DERIVED_TITLE_CHARS),
        cut(text or title, _DERIVED_DESCRIPTION_CHARS),
    )


def _not_saved(
    failure: OperationFailed | OperationTimedOut, scope: MemoryScope
) -> OperationFailed | OperationTimedOut:
    """The same failure, saying that nothing was saved and what else saves it.

    A permission that was refused covers the file as well, so it names no
    other way.
    """

    error = failure.error
    sentence = f"{error.agent_sentence} The document is not saved."
    if error.category is not SyscallErrorCategory.POLICY:
        store = (
            "me.userdir/memory"
            if scope is MemoryScope.PERSONAL
            else "me.workspace/memory, or me.workspace/.perdura/memory in a "
            "workspace opened on a folder"
        )
        sentence += f" An ordinary Markdown file you write in {store} is memory too."
    return type(failure)(error.model_copy(update={"agent_sentence": sentence}))


@builtin_tool(module="wiki")
class WriteMemoryTool(Tool):
    """Write or replace one memory document at the path the Agent chose."""

    contract = tool_contract(
        name="write",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"memory.write_entry"}),
        ),
        description=(
            "Save one fact later work needs but cannot observe again, with "
            "exact values and absolute dates. An existing path is replaced "
            "whole, and the document's index row is kept. title and "
            "description default to the first heading and first line; "
            "description says when the document applies. type 'insight' is a "
            "durable fact, 'diary' records events. scope='personal' selects "
            "Personal memory. path is a .md name, a /name link target or a "
            "Path, never an index. A sources resource is a URL, a /path or "
            "message:<id>, which is not resolved. stale_after YYYY-MM-DD means "
            "that day's start in UTC."
        ),
        signature=(
            "await wiki.write(path: str | Path, content: str, *, "
            f"type: {_RENDERED_CONCEPT_TYPES} = 'insight', "
            "title: str | None = None, description: str | None = None, "
            f"scope: {_RENDERED_SCOPES} = '{MemoryScope.WORKSPACE.value}', "
            "tags: list[str] | None = None, resource: str = '', "
            f"sources: list[{_MEMORY_SOURCE_TYPE}] | None = None, "
            f"status: {_RENDERED_STATUSES} = '{MemoryStatus.STABLE.value}', "
            "stale_after: str | date | datetime | float | None = None) -> str"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        path: str | Path,
        content: str,
        *,
        type: MemoryConceptType | str = MemoryConceptType.INSIGHT,
        title: str | None = None,
        description: str | None = None,
        scope: MemoryScope | str = MemoryScope.WORKSPACE,
        tags: list[str] | None = None,
        resource: str = "",
        sources: list[MemorySource | JsonObject] | None = None,
        status: MemoryStatus | str = MemoryStatus.STABLE,
        stale_after: str | date | datetime | float | None = None,
    ) -> str:
        path_text, as_file = stated_path(path, parameter="path", operation="wiki.write")
        stated_scope = MemoryScope(str(scope))
        derived_title, derived_description = _title_and_description(
            content, stem=PurePath(path_text).stem
        )
        entry: JsonObject = {
            "path": path_text,
            "type": str(type),
            "title": derived_title if title is None else title,
            "content": content,
            "description": derived_description if description is None else description,
            "tags": list(tags or ()),
            "resource": resource,
            "sources": [_source_payload(source) for source in sources or ()],
            "status": str(status),
            "stale_after": stale_after_wire(stale_after),
        }
        try:
            result = await self._ctx.sys_call(
                "memory.write_entry",
                {"scope": stated_scope.value, "entry": entry, "as_file": as_file},
            )
        except (OperationFailed, OperationTimedOut) as failure:
            raise _not_saved(failure, stated_scope) from failure
        written = _WRITTEN_ADAPTER.validate_python(result)
        for path_written, sha256 in {
            written["document_file"]: written["sha256"],
            **{index["path"]: index["sha256"] for index in written["index_files"]},
        }.items():
            self._ctx.register_grounded_write_grant(path=path_written, sha256=sha256)
        return written["path"]


@builtin_tool(module="wiki")
class SearchMemoryTool(Tool):
    """Keyword search over the Job's own memory store, the instance's, or both."""

    contract = tool_contract(
        name="search",
        description=(
            "Keyword search over title, tags, path, description, body, type and "
            "resource; pass context=<AgentHandle> for one store or omit it to search all stores you may read. A tags filter names a subtree so tags=['project'] "
            "also returns documents tagged project/perdura. "
            "Hits come best match first: path is the document's name ending in "
            ".md, and excerpt is the body lines the query matched, empty when "
            "it matched only the title or frontmatter. "
            "path_prefix restricts the search to "
            "one directory, a name or the absolute Path of a directory "
            "inside a store. limit, at least 1, and offset, at least 0, page the "
            "hits and any other value is refused; limit is a page, not "
            "the store total. An empty list means this query had no literal "
            "match; a known document path, including one you just wrote, remains "
            "usable regardless of this query's hit count."
        ),
        signature=(
            f"await wiki.search(query: str, *, context: {_RENDERED_STORES} | None = None, "
            "type: str | None = None, "
            "tags: list[str] | None = None, path_prefix: str | Path | None = None, "
            "limit: int = 10, offset: int = 0) -> list[MemorySearchHitDict]"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"memory.search_entries"}),
        ),
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        query: str,
        *,
        context: AgentHandle | None = None,
        type: str | None = None,
        tags: list[str] | None = None,
        path_prefix: str | Path | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        prefix_text: str | None = None
        prefix_as_file = False
        if path_prefix is not None:
            prefix_text, prefix_as_file = stated_path(
                path_prefix, parameter="path_prefix", operation="wiki.search"
            )
        result = await self._ctx.sys_call(
            "memory.search_entries",
            {
                "query": query,
                "context_id": None if context is None else context.context_id,
                "type": type,
                "tags": list(tags or ()),
                "path_prefix": prefix_text,
                "path_prefix_as_file": prefix_as_file,
                "limit": limit,
                "offset": offset,
            },
        )
        if not isinstance(result, list):
            raise RuntimeError(
                "memory_driver.py:wiki.search: expected a list of hits from "
                f"the memory driver; actual_type={_type_name(result)!r}"
            )
        hits: list[dict[str, object]] = []
        for item in result:
            hit = WikiSearchHit.model_validate(item)
            hits.append(
                {
                    "path": hit.path,
                    "context_id": str(hit.context_id),
                    "title": hit.title,
                    "excerpt": hit.excerpt,
                }
            )
        return hits


@builtin_tool(module="wiki")
class ReadMemoryTool(Tool):
    """Read one memory document by its path."""

    contract = tool_contract(
        name="read",
        description=(
            "Read one memory document. path is a wiki.search hit passed as it "
            "is; a name ending in .md, a link target /name, or a directory row "
            "such as projects/ (each requires context=<AgentHandle> to select its "
            "store); or an absolute Path of a file or directory in a store. A directory with no index.md reads as an empty index without creating files."
        ),
        signature=(
            "await wiki.read(path: str | Path | MemorySearchHitDict, *, "
            f"context: {_RENDERED_STORES} | None = None) -> MemoryRecordDict"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"memory.read_entry"}),
        ),
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        path: str | Path | Mapping[str, object],
        *,
        context: AgentHandle | None = None,
    ) -> dict[str, object]:
        stated_scope = None if context is None else context.context_id
        as_file = False
        if isinstance(path, Mapping):
            hit_path = path.get("path")
            if stated_scope is None:
                hit_scope = path.get("context_id")
                stated_scope = None if hit_scope is None else str(hit_scope)
            path_text, as_file = stated_path(
                hit_path, parameter="path", operation="wiki.read"
            )
        else:
            path_text, as_file = stated_path(
                path, parameter="path", operation="wiki.read"
            )
        result = await self._ctx.sys_call(
            "memory.read_entry",
            {"context_id": stated_scope, "path": path_text, "as_file": as_file},
        )
        return _read_value(result, operation="wiki.read")


class MemoryAction(StrEnum):
    WRITE = "memory.write_entry"
    READ = "memory.read_entry"
    SEARCH = "memory.search_entries"


@runtime_checkable
class _BoundMemory(MemoryRuntime, MemoryPermissionRuntime, Protocol):
    """A memory runtime that also carries its filesystem authority."""


class PreparedMemoryStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner: ContextId
    root: Path
    access: MemoryAccessTarget


class PreparedMemoryCall(BaseModel):
    """One call after admission: its stores and the name it gives inside them."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    action: MemoryAction
    arguments: JsonObject
    stores: tuple[PreparedMemoryStore, ...]
    # A document name, or the prefix a search is narrowed to; empty for a
    # search over whole stores.
    name: str
    names_an_index: bool
    context_id: ContextId
    operation_id: OperationId

    @property
    def access(self) -> FileAccess:
        return (
            FileAccess.READ_WRITE
            if self.action is MemoryAction.WRITE
            else FileAccess.READ_ONLY
        )


def _preparation(
    action: MemoryAction,
) -> Callable[[MemoryDriver, JsonObject, StepKernelCtx], Awaitable[PreparedEffectPort]]:
    async def prepare(
        driver: MemoryDriver, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await driver.prepare(action, arguments, ctx)

    return prepare


class MemoryDriver:
    """KernelOpsDriver that installs the named `memory.*` kernel ops.

    Memory is one-shot: every crossing is a named, typed kernel op dispatched
    via `sys_call`. There is no durable handle, so the driver holds no fd state.
    """

    def __init__(self) -> None:
        self._op_lock = asyncio.Lock()

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return [
            # Every memory call queues on one driver-wide lock, so a call waits
            # for the store access ahead of it as well as its own.
            kernel_op(
                action.value,
                KernelMethodBinding(cls._call, action, cls),
                prepare=KernelPreparationBinding(_preparation(action), owner_type=cls),
                ceiling=SyscallCeiling.SETTLE,
                # A memory store is a place: the call names which one, and the
                # sandbox profile decides the access.
                scope_argument=ScopeArgument(
                    judged=ScopeJudgement.PLACE, tool=tool, argument="context_id"
                ),
            )
            for action, tool in (
                (MemoryAction.WRITE, "write"),
                (MemoryAction.READ, "read"),
                (MemoryAction.SEARCH, "search"),
            )
        ]

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _call(
        self, action: MemoryAction, arguments: JsonObject, ctx: StepKernelCtx
    ) -> SyscallResult | JsonValue:
        return await (await self.prepare(action, arguments, ctx)).invoke(ctx)

    async def prepare(
        self, action: MemoryAction, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        """Name the stores and the document of one call, once."""

        operation = action.value
        source = arguments
        path_member = "path"
        stated_store = arguments.get("context_id")
        if action is MemoryAction.WRITE:
            entry = arguments.get("entry")
            if not isinstance(entry, dict):
                raise ValueError("Memory write requires its entry mapping")
            source = entry
            if arguments.get("scope") is not None:
                stated_store = str(_scoped_store(arguments["scope"], ctx))
        elif action is MemoryAction.SEARCH:
            path_member = "path_prefix"
        owner = (
            None
            if stated_store is None
            else _require_store(
                stated_store, operation=operation, offered=ctx.memory_context_ids()
            )
        )
        name = ""
        names_an_index = False
        if action is MemoryAction.SEARCH and not source.get(path_member):
            stores = self._bound_stores(ctx) if owner is None else (owner,)
        else:
            try:
                admitted = admit_memory_path(
                    _require_text(
                        source.get(path_member),
                        field_name=path_member,
                        operation=operation,
                    ),
                    owner=owner,
                    roots={
                        store: self._require_runtime(ctx, store).root
                        for store in self._bound_stores(ctx)
                    },
                    as_file=arguments.get(
                        "path_prefix_as_file"
                        if action is MemoryAction.SEARCH
                        else "as_file"
                    )
                    is True,
                    operation=operation,
                )
            except MemoryOwnerRequired as error:
                raise MemoryOwnerUnknown(
                    operation=operation, stated=stated_store, offered=error.offered
                ) from error
            stores = (admitted.context_id,)
            name = admitted.name
            names_an_index = admitted.kind is MemoryPathKind.INDEX
            if action is MemoryAction.SEARCH and names_an_index:
                directory = directory_of(name)
                name = f"{directory}/" if directory else ""
        if not stores:
            raise MemoryBackendMissing("No admitted memory provider is available")
        access = (
            FileAccess.READ_WRITE
            if action is MemoryAction.WRITE
            else FileAccess.READ_ONLY
        )
        prepared = []
        for store in stores:
            runtime = self._require_runtime(ctx, store)
            prepared.append(
                PreparedMemoryStore(
                    owner=store,
                    root=runtime.root,
                    access=await runtime.prepare_access(access),
                )
            )
        command = PreparedMemoryCall(
            action=action,
            arguments=arguments,
            stores=tuple(prepared),
            name=name,
            names_an_index=names_an_index,
            context_id=ctx.context_id,
            operation_id=ctx.operation_id,
        )
        return PreparedEffect(
            provider_input=command,
            _execute=self._execute,
            requirements=tuple(
                requirement
                for store in command.stores
                for requirement in (
                    store.access.requirement,
                    *store.access.additional_requirements,
                )
            ),
            ownership=_ownership(command),
        )

    async def _execute(
        self, command: PreparedMemoryCall, ctx: StepKernelCtx
    ) -> JsonValue:
        while True:
            try:
                return await self._execute_with_access(command, ctx)
            except PermissionUnavailableError as error:
                await ctx.require_permissions(
                    error.requirements,
                    reason="Access the actual prepared memory filesystem targets",
                    ownership=_ownership(command),
                )

    async def _execute_with_access(
        self, command: PreparedMemoryCall, ctx: StepKernelCtx
    ) -> JsonValue:
        if (command.context_id, command.operation_id) != (
            ctx.context_id,
            ctx.operation_id,
        ):
            raise PermissionError("Prepared memory call belongs to another source")
        async with AsyncExitStack() as stack:
            runtimes: list[_BoundMemory] = []
            for store in command.stores:
                _require_store(
                    str(store.owner),
                    operation=command.action.value,
                    offered=ctx.memory_context_ids(),
                )
                runtime = self._require_runtime(ctx, store.owner)
                if runtime.root != store.root:
                    raise PermissionError("Prepared memory resource changed")
                await stack.enter_async_context(
                    runtime.hold_access(command.access, store.access)
                )
                runtimes.append(runtime)
            async with self._op_lock:
                for store in command.stores:
                    await ctx.authorize_memory(store.owner, command.access)
                if command.action is MemoryAction.WRITE:
                    result: object = await self._write(command, runtimes[0], ctx)
                elif command.action is MemoryAction.READ:
                    result = await self._read(command, runtimes[0])
                else:
                    result = await self._search(command, runtimes)
            return _JSON_VALUE_ADAPTER.validate_python(result)

    def _bound_stores(self, ctx: StepKernelCtx) -> tuple[ContextId, ...]:
        return tuple(
            store
            for store in ctx.memory_context_ids()
            if ctx.resolve_memory_runtime(store) is not None
        )

    def _require_runtime(self, ctx: StepKernelCtx, store: ContextId) -> _BoundMemory:
        """The runtime of the named store, read from the Step context, never bound.

        Binding belongs to Job admission and to the Host's start, so a store
        holding no runtime is one whose memory plugin is not selected, or whose
        binding failed, rather than something this driver can bind on the spot.
        """

        runtime = ctx.resolve_memory_runtime(store)
        if runtime is None:
            raise MemoryBackendMissing(
                "memory_driver.py:MemoryDriver._require_runtime: the "
                f"{store!s} memory store holds no runtime for this Job, so no "
                "concept in it can be reached; a runtime is bound only when a "
                "memory plugin is selected and its store opened; "
                f"context_id={str(store)!r} run_id={ctx.run_id!r}",
                store="workspace" if store == ctx.workspace_context_id else "personal",
            )
        if not isinstance(runtime, _BoundMemory):
            raise PermissionError("Memory provider has no bound filesystem authority")
        return runtime

    async def _write(
        self, command: PreparedMemoryCall, runtime: _BoundMemory, ctx: StepKernelCtx
    ) -> _WrittenDocument:
        if command.names_an_index:
            raise MemoryIndexNotWritten(path=command.name)
        entry = command.arguments["entry"]
        if not isinstance(entry, dict):
            raise ValueError("Memory write requires its entry mapping")
        path = await runtime.upsert(
            _written_record(
                entry, path=command.name, ctx=ctx, operation=command.action.value
            )
        )
        document = await _written_file(runtime, path)
        indexes = [index_name_for(path)]
        if isinstance(runtime, MemoryFileEvidence):
            indexes.extend(runtime.mutated_index_names())
        return {
            "path": path,
            "document_file": document["path"],
            "sha256": document["sha256"],
            "content_bytes": document["content_bytes"],
            "index_files": [
                await _written_file(runtime, name) for name in dict.fromkeys(indexes)
            ],
        }

    async def _read(
        self, command: PreparedMemoryCall, runtime: _BoundMemory
    ) -> JsonObject:
        """Read one concept, or fail naming the path.

        The store reports a missing concept with the absolute file it looked for.
        That is the right message for the store and the wrong one for an Agent,
        which knows a path and nothing about the filesystem.
        """

        try:
            return _data_from_record(await runtime.get(command.name))
        except UnreadableMemoryDocument as error:
            if command.names_an_index:
                raise
            raise MemoryDocumentUnreadable(
                path=error.path, reason=error.reason
            ) from error
        except LookupError as error:
            if command.names_an_index:
                # The file is absent. This record must not create it.
                return _data_from_record(
                    MemoryRecord(path=command.name, type="index", title="", content="")
                )
            raise MemoryEntryNotFound(
                operation=command.action.value, path=command.name
            ) from error

    async def _search(
        self, command: PreparedMemoryCall, runtimes: Sequence[MemoryRuntime]
    ) -> list[JsonObject]:
        """Rank one store, or several, against the query; each hit names its file.

        Every store scores on one relevance scale, so hits from all of them are
        merged by score before the page is cut, and paging counts across them.
        Each hit carries the document name of the ranked concept, its store, its
        title and the body lines the query matched.
        """

        operation = command.action.value
        args = command.arguments
        raw_type = args.get("type")
        filters = MemorySearchFilters(
            type=raw_type if isinstance(raw_type, str) and raw_type else None,
            tags=_validated_tags(
                args.get("tags"), operation=operation, path=command.name
            ),
            path_prefix=command.name or None,
        )
        query = _optional_text(
            args.get("query"), field_name="query", operation=operation
        )
        limit = _paging_count(
            args.get("limit"), parameter="limit", operation=operation, fallback=10
        )
        offset = _paging_count(
            args.get("offset"), parameter="offset", operation=operation, fallback=0
        )
        ranked: list[tuple[ContextId, MemorySearchHit]] = []
        for store, runtime in zip(command.stores, runtimes, strict=True):
            found = await runtime.search(
                query, filters=filters, limit=offset + limit, offset=0
            )
            ranked.extend((store.owner, hit) for hit in found)
        ranked.sort(
            key=lambda item: (-item[1].score, str(item[0]), item[1].record.path)
        )
        return [
            WikiSearchHit(
                path=hit.record.path,
                context_id=store,
                title=hit.record.title,
                excerpt=memory_excerpt(hit.matched_lines),
            ).model_dump(mode="json")
            for store, hit in ranked[offset : offset + limit]
        ]


def _ownership(command: PreparedMemoryCall) -> tuple[PermissionRequirement, ...]:
    return tuple(item for store in command.stores for item in store.access.ownership)


__all__ = [
    "MemoryBackendMissing",
    "MemoryDocumentUnreadable",
    "MemoryDriver",
    "MemoryEntryNotFound",
    "MemoryIndexNotWritten",
    "MemoryOwnerUnknown",
    "MemoryPagingInvalid",
    "ReadMemoryTool",
    "SearchMemoryTool",
    "WriteMemoryTool",
]
