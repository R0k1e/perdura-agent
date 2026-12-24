"""Three memory tools operate on explicitly authorized Context-owned documents."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path, PurePath

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.scope_write import ScopeArgument, ScopeJudgement
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PluginKernelOpCallable,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.memory_path import (
    MemoryOwnerRequired,
    MemoryPathKind,
    admit_memory_path,
    document_name,
)
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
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
from perdura.abi.plugin.permission import PermissionUnavailableError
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


def _scoped_store(args: Mapping[str, object], ctx: StepKernelCtx) -> JsonObject:
    """The arguments with the store a write's scope names as its context_id.

    The workspace store is the memory of the workspace root, which Personal
    is for itself; the personal store is the Personal Context's.
    """

    stated = args.get("scope")
    if stated is None:
        return _JSON_OBJECT_ADAPTER.validate_python(dict(args))
    try:
        scope = MemoryScope(str(stated))
    except ValueError as error:
        raise ValueError(
            f"wiki.write scope is 'workspace' or 'personal'; scope={stated!r}"
        ) from error
    # The lineage is root first, so its first Context is Personal; the
    # workspace is the Context that recorded itself one.
    workspace = ctx.workspace_context_id
    owner = (
        ctx.context_lineage[0]
        if scope is MemoryScope.PERSONAL or workspace is None
        else workspace
    )
    return _JSON_OBJECT_ADAPTER.validate_python({**args, "context_id": str(owner)})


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


async def _require_concept(
    runtime: MemoryRuntime,
    path: str,
    *,
    operation: str,
) -> MemoryRecord:
    """Read one concept, or fail naming the path.

    The store reports a missing concept with the absolute file it looked for.
    That is the right message for the store and the wrong one for an Agent,
    which knows a path and nothing about the filesystem.
    """

    try:
        return await runtime.get(path)
    except UnreadableMemoryDocument as error:
        raise MemoryDocumentUnreadable(path=error.path, reason=error.reason) from error
    except LookupError as error:
        raise MemoryEntryNotFound(operation=operation, path=path) from error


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


def _validated_concept_type(
    value: object,
    *,
    operation: str,
    path: str,
) -> MemoryConceptType:
    """The type perdura writes, which is one of the values perdura defines.

    Reading accepts any type at all; only production is closed.
    """

    text = value.value if isinstance(value, MemoryConceptType) else str(value).strip()
    if text not in _CONCEPT_TYPE_MEMBERS:
        raise OperationRefused(
            f"{operation}: type must be one of {', '.join(_CONCEPT_TYPE_MEMBERS)}.",
            details={"path": path, "actual": str(value)},
        )
    return MemoryConceptType(text)


def _validated_status(
    value: object,
    *,
    operation: str,
    path: str,
) -> MemoryStatus:
    text = value.value if isinstance(value, MemoryStatus) else str(value).strip()
    if text not in _STATUS_MEMBERS:
        raise OperationRefused(
            f"{operation}: status must be one of {', '.join(_STATUS_MEMBERS)}.",
            details={"path": path, "actual": str(value)},
        )
    return MemoryStatus(text)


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


def _run_actor(
    ctx: StepKernelCtx, *, store: ContextId, operation: str
) -> MemoryActorEvent:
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
    ctx: StepKernelCtx,
    store: ContextId,
    operation: str,
) -> MemoryRecord:
    """One concept as the Agent stated it, plus the author perdura knows."""

    path = document_name(
        _require_text(entry.get("path"), field_name="path", operation=operation)
    )
    content = _optional_text(
        entry.get("content"), field_name="content", operation=operation
    )
    return MemoryRecord(
        path=path,
        type=_validated_concept_type(
            entry.get("type"), operation=operation, path=path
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
        status=_validated_status(
            entry.get("status", MemoryStatus.STABLE.value),
            operation=operation,
            path=path,
        ),
        stale_after=_validated_stale_after(
            entry.get("stale_after"), operation=operation, path=path
        ),
        generated=_run_actor(ctx, store=store, operation=operation),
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


def _absolute_document_path(runtime: MemoryRuntime, document_path: str) -> Path:
    """The markdown file that holds one concept in this runtime's store."""

    return (runtime.root / document_path).resolve()


async def _written_file_payload(
    runtime: MemoryRuntime, document_path: str
) -> JsonObject:
    """Absolute path and after-content hash of one Host kernel write."""

    file_path = _absolute_document_path(runtime, document_path)
    if not isinstance(runtime, MemoryPermissionRuntime):
        raise PermissionError("Memory evidence requires its bound filesystem authority")
    text = await runtime.read_evidence(document_path)
    encoded = text.encode("utf-8")
    return _JSON_OBJECT_ADAPTER.validate_python(
        {
            "path": str(file_path),
            "sha256": sha256_hex(text),
            "content_bytes": len(encoded),
        }
    )


def _name_from_write_result(result: object, *, operation: str) -> str:
    if not isinstance(result, dict):
        raise RuntimeError(
            f"memory_driver.py:{operation}: expected a mapping from the memory "
            f"driver; actual_type={type(result).__name__!r}"
        )
    path = result.get("path")
    if not isinstance(path, str) or not path:
        raise RuntimeError(
            f"memory_driver.py:{operation}: expected the document name from the "
            f"memory driver; actual={path!r}"
        )
    return path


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
        result = await self._ctx.sys_call(
            "memory.write_entry",
            {"scope": stated_scope.value, "entry": entry, "as_file": as_file},
        )
        written = _name_from_write_result(result, operation="wiki.write")
        if isinstance(result, dict):
            document_file = result.get("document_file")
            sha256 = result.get("sha256")
            if isinstance(document_file, str) and isinstance(sha256, str) and sha256:
                self._ctx.register_grounded_write_grant(
                    path=document_file, sha256=sha256
                )
            granted: set[str] = set()
            index_file = result.get("index_file")
            index_sha256 = result.get("index_sha256")
            if (
                isinstance(index_file, str)
                and isinstance(index_sha256, str)
                and index_sha256
            ):
                self._ctx.register_grounded_write_grant(
                    path=index_file, sha256=index_sha256
                )
                granted.add(index_file)
            extra_indexes = result.get("index_files")
            if isinstance(extra_indexes, list):
                for item in extra_indexes:
                    if not isinstance(item, dict):
                        continue
                    extra_path = item.get("path")
                    extra_sha = item.get("sha256")
                    if (
                        isinstance(extra_path, str)
                        and extra_path
                        and extra_path not in granted
                        and isinstance(extra_sha, str)
                        and extra_sha
                    ):
                        self._ctx.register_grounded_write_grant(
                            path=extra_path, sha256=extra_sha
                        )
                        granted.add(extra_path)
        return written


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


class PreparedMemoryStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner: ContextId
    root: Path
    access: MemoryAccessTarget


class PreparedMemoryCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    action: MemoryAction
    arguments: JsonObject
    stores: tuple[PreparedMemoryStore, ...]
    context_id: ContextId
    operation_id: OperationId


class MemoryDriver:
    """KernelOpsDriver that installs the named `memory.*` kernel ops.

    Memory is one-shot: every crossing is a named, typed kernel op dispatched
    via `sys_call`. There is no durable handle, so the driver holds no fd state.
    """

    def __init__(self) -> None:
        self._op_lock = asyncio.Lock()

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        providers: tuple[
            tuple[
                str,
                str,
                PluginKernelOpCallable,
                Callable[
                    [MemoryDriver, JsonObject, StepKernelCtx],
                    Awaitable[PreparedEffectPort],
                ],
            ],
            ...,
        ] = (
            (
                "memory.write_entry",
                "write",
                cls._memory_write_entry,
                cls._prepare_write,
            ),
            ("memory.read_entry", "read", cls._memory_read_entry, cls._prepare_read),
            (
                "memory.search_entries",
                "search",
                cls._memory_search_entries,
                cls._prepare_search,
            ),
        )
        return [
            # Every memory call queues on one driver-wide lock, so a call waits
            # for the store access ahead of it as well as its own.
            kernel_op(
                name,
                provider,
                prepare=KernelPreparationBinding(prepare, owner_type=cls),
                ceiling=SyscallCeiling.SETTLE,
                # A memory store is a place: the call names which one, and the
                # sandbox profile decides the access.
                scope_argument=ScopeArgument(
                    judged=ScopeJudgement.PLACE, tool=tool, argument="context_id"
                ),
            )
            for name, tool, provider, prepare in providers
        ]

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare_write(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare(MemoryAction.WRITE, arguments, ctx)

    async def _prepare_read(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare(MemoryAction.READ, arguments, ctx)

    async def _prepare_search(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare(MemoryAction.SEARCH, arguments, ctx)

    async def _prepare(
        self, action: MemoryAction, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if action is MemoryAction.WRITE:
            arguments = _scoped_store(arguments, ctx)
        frozen = dict(arguments)
        stores: tuple[ContextId, ...]
        if action is MemoryAction.WRITE:
            entry = arguments.get("entry")
            if not isinstance(entry, dict):
                raise ValueError("Memory write requires its entry mapping")
            owner, _runtime, name, _kind = self._admit(
                _require_text(
                    entry.get("path"), field_name="path", operation=action.value
                ),
                arguments,
                ctx,
                operation=action.value,
                as_file=arguments.get("as_file") is True,
            )
            frozen["entry"] = {**entry, "path": name}
            frozen["context_id"] = str(owner)
            frozen["as_file"] = False
            stores = (owner,)
        elif action is MemoryAction.READ:
            owner, _runtime, name, _kind = self._admit(
                _require_text(
                    arguments.get("path"), field_name="path", operation=action.value
                ),
                arguments,
                ctx,
                operation=action.value,
                as_file=arguments.get("as_file") is True,
            )
            frozen.update(path=name, context_id=str(owner), as_file=False)
            stores = (owner,)
        else:
            prefix = arguments.get("path_prefix")
            if isinstance(prefix, str) and prefix:
                owner, _runtime, name, kind = self._admit(
                    prefix,
                    arguments,
                    ctx,
                    operation=action.value,
                    as_file=arguments.get("path_prefix_as_file") is True,
                )
                if kind is MemoryPathKind.INDEX:
                    directory = directory_of(name)
                    name = f"{directory}/" if directory else ""
                frozen.update(
                    path_prefix=name, path_prefix_as_file=False, context_id=str(owner)
                )
                stores = (owner,)
            elif arguments.get("context_id") is not None:
                owner = _require_store(
                    arguments.get("context_id"),
                    operation=action.value,
                    offered=ctx.memory_context_ids(),
                )
                stores = (owner,)
            else:
                stores = tuple(
                    store
                    for store in ctx.memory_context_ids()
                    if ctx.resolve_memory_runtime(store) is not None
                )
        if not stores:
            raise MemoryBackendMissing("No admitted memory provider is available")
        access = (
            FileAccess.READ_WRITE
            if action is MemoryAction.WRITE
            else FileAccess.READ_ONLY
        )
        prepared_stores = []
        for owner in stores:
            runtime = self._require_runtime(ctx, owner)
            if not isinstance(runtime, MemoryPermissionRuntime):
                raise PermissionError(
                    "Memory provider has no bound filesystem authority"
                )
            target = await runtime.prepare_access(access)
            prepared_stores.append(
                PreparedMemoryStore(owner=owner, root=runtime.root, access=target)
            )
        command = PreparedMemoryCall(
            action=action,
            arguments=_JSON_OBJECT_ADAPTER.validate_python(frozen),
            stores=tuple(prepared_stores),
            context_id=ctx.context_id,
            operation_id=ctx.operation_id,
        )
        return PreparedEffect(
            provider_input=command,
            _execute=self._execute_prepared,
            requirements=tuple(
                requirement
                for store in command.stores
                for requirement in (
                    store.access.requirement,
                    *store.access.additional_requirements,
                )
            ),
            ownership=tuple(
                item for store in command.stores for item in store.access.ownership
            ),
        )

    async def _execute_prepared(
        self, command: PreparedMemoryCall, ctx: StepKernelCtx
    ) -> JsonValue:
        while True:
            try:
                return await self._execute_with_access(command, ctx)
            except PermissionUnavailableError as error:
                await ctx.require_permissions(
                    error.requirements,
                    reason="Access the actual prepared memory filesystem targets",
                    ownership=tuple(
                        item
                        for store in command.stores
                        for item in store.access.ownership
                    ),
                )

    async def _execute_with_access(
        self, command: PreparedMemoryCall, ctx: StepKernelCtx
    ) -> JsonValue:
        if (
            command.context_id,
            command.operation_id,
        ) != (ctx.context_id, ctx.operation_id):
            raise PermissionError("Prepared memory call belongs to another source")
        access = (
            FileAccess.READ_WRITE
            if command.action is MemoryAction.WRITE
            else FileAccess.READ_ONLY
        )
        async with AsyncExitStack() as stack:
            for store in command.stores:
                runtime = self._require_runtime(ctx, store.owner)
                if runtime.root != store.root or not isinstance(
                    runtime, MemoryPermissionRuntime
                ):
                    raise PermissionError("Prepared memory resource changed")
                await stack.enter_async_context(
                    runtime.hold_access(access, store.access)
                )
            arguments = dict(command.arguments)
            result: object
            if command.action is MemoryAction.WRITE:
                result = await self._memory_write_entry(arguments, ctx)
            elif command.action is MemoryAction.READ:
                result = await self._memory_read_entry(arguments, ctx)
            else:
                if arguments.get("context_id") is None and tuple(
                    ctx.memory_context_ids()
                ) != tuple(store.owner for store in command.stores):
                    raise PermissionError("Prepared memory search resources changed")
                result = await self._memory_search_entries(arguments, ctx)
            return _JSON_VALUE_ADAPTER.validate_python(result)

    def _require_runtime(self, ctx: StepKernelCtx, store: ContextId) -> MemoryRuntime:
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
        return runtime

    def _bound_roots(self, ctx: StepKernelCtx) -> dict[ContextId, Path]:
        return {
            store: runtime.root
            for store in ctx.memory_context_ids()
            for runtime in (ctx.resolve_memory_runtime(store),)
            if runtime is not None
        }

    def _admit(
        self,
        path: str,
        args: Mapping[str, object],
        ctx: StepKernelCtx,
        *,
        operation: str,
        as_file: bool,
    ) -> tuple[ContextId, MemoryRuntime, str, MemoryPathKind]:
        roots = self._bound_roots(ctx)
        stated = args.get("context_id")
        scope = (
            None
            if stated is None
            else _require_store(
                stated, operation=operation, offered=ctx.memory_context_ids()
            )
        )
        try:
            admitted = admit_memory_path(
                path,
                owner=scope,
                roots=roots,
                as_file=as_file,
                operation=operation,
            )
        except MemoryOwnerRequired as error:
            raise MemoryOwnerUnknown(
                operation=operation,
                stated=stated,
                offered=error.offered,
            ) from error
        return (
            admitted.context_id,
            self._require_runtime(ctx, admitted.context_id),
            admitted.name,
            admitted.kind,
        )

    async def _memory_write_entry(
        self,
        args: Mapping[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        args = _scoped_store(args, ctx)
        async with self._op_lock:
            entry = args.get("entry")
            if not isinstance(entry, dict):
                raise OperationRefused(
                    "memory.write_entry: an 'entry' mapping is required.",
                    details={
                        "actual_type": type(entry).__name__,
                        "arguments": sorted(args),
                    },
                )
            as_file = args.get("as_file") is True
            store, runtime, document_path, kind = self._admit(
                _require_text(
                    entry.get("path"), field_name="path", operation="memory.write_entry"
                ),
                args,
                ctx,
                operation="memory.write_entry",
                as_file=as_file,
            )
            if kind is MemoryPathKind.INDEX:
                raise MemoryIndexNotWritten(path=document_path)
            record = _written_record(
                _JSON_OBJECT_ADAPTER.validate_python({**entry, "path": document_path}),
                ctx=ctx,
                store=store,
                operation="memory.write_entry",
            )
            await ctx.authorize_memory(store, FileAccess.READ_WRITE)
            written_path = await runtime.upsert(record)
            document = await _written_file_payload(runtime, written_path)
            own_index_name = index_name_for(written_path)
            index = await _written_file_payload(runtime, own_index_name)
            mutated = getattr(runtime, "mutated_index_names", None)
            names = mutated() if callable(mutated) else (own_index_name,)
            seen: set[str] = set()
            index_files: list[JsonObject] = []
            for name in names:
                if not isinstance(name, str) or not name or name in seen:
                    continue
                seen.add(name)
                index_files.append(await _written_file_payload(runtime, name))
            if own_index_name not in seen:
                index_files.insert(0, index)
            return _JSON_OBJECT_ADAPTER.validate_python(
                {
                    "path": written_path,
                    "sha256": document["sha256"],
                    "content_bytes": document["content_bytes"],
                    "document_file": document["path"],
                    "index_file": index["path"],
                    "index_sha256": index["sha256"],
                    "index_content_bytes": index["content_bytes"],
                    "index_files": index_files,
                }
            )

    async def _memory_read_entry(
        self,
        args: Mapping[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        async with self._op_lock:
            path = _require_text(
                args.get("path"), field_name="path", operation="memory.read_entry"
            )
            _store, runtime, document_path, kind = self._admit(
                path,
                args,
                ctx,
                operation="memory.read_entry",
                as_file=args.get("as_file") is True,
            )
            await ctx.authorize_memory(_store, FileAccess.READ_ONLY)
            if kind is MemoryPathKind.INDEX:
                try:
                    record = await runtime.get(document_path)
                except LookupError:
                    # The file is absent. This record must not create it.
                    record = MemoryRecord(
                        path=document_path,
                        type="index",
                        title="",
                        content="",
                    )
            else:
                record = await _require_concept(
                    runtime, document_path, operation="memory.read_entry"
                )
            return dict(_data_from_record(record))

    async def _memory_search_entries(
        self,
        args: Mapping[str, object],
        ctx: StepKernelCtx,
    ) -> list[dict[str, object]]:
        """Rank one store, or both, against the query; each hit names its file.

        An absolute `path_prefix` is a directory inside one store, so it names
        that store as well as the prefix within it.

        Both stores score on one relevance scale, so hits from both are merged
        by score before the page is cut, and paging counts across both. Each
        hit carries the document name of the ranked concept, its store, its
        title and the body lines the query matched.
        """

        async with self._op_lock:
            operation = "memory.search_entries"
            stated_store = args.get("context_id")
            stated_prefix = args.get("path_prefix")
            prefix = stated_prefix if isinstance(stated_prefix, str) else ""
            as_file = args.get("path_prefix_as_file") is True
            runtimes: tuple[tuple[ContextId, MemoryRuntime], ...]
            prefix_in_store = prefix
            if prefix:
                store, runtime, name, kind = self._admit(
                    prefix,
                    args,
                    ctx,
                    operation=operation,
                    as_file=as_file,
                )
                runtimes = ((store, runtime),)
                if kind is MemoryPathKind.INDEX:
                    directory = directory_of(name)
                    prefix_in_store = f"{directory}/" if directory else ""
                else:
                    prefix_in_store = name
            elif stated_store is None:
                runtimes = tuple(
                    (store, runtime)
                    for store in ctx.memory_context_ids()
                    for runtime in (ctx.resolve_memory_runtime(store),)
                    if runtime is not None
                )
                if not runtimes:
                    self._require_runtime(ctx, ctx.context_id)
            else:
                named = _require_store(
                    stated_store, operation=operation, offered=ctx.memory_context_ids()
                )
                runtimes = ((named, self._require_runtime(ctx, named)),)
            raw_type = args.get("type")
            filters = MemorySearchFilters(
                type=str(raw_type) if isinstance(raw_type, str) and raw_type else None,
                tags=_validated_tags(
                    args.get("tags"),
                    operation=operation,
                    path=prefix_in_store,
                ),
                path_prefix=prefix_in_store or None,
            )
            query = _optional_text(
                args.get("query"), field_name="query", operation=operation
            )
            limit = _paging_count(
                args.get("limit"), parameter="limit", operation=operation, fallback=10
            )
            offset = _paging_count(
                args.get("offset"),
                parameter="offset",
                operation=operation,
                fallback=0,
            )
            ranked: list[tuple[ContextId, MemorySearchHit]] = []
            for store, runtime in runtimes:
                await ctx.authorize_memory(store, FileAccess.READ_ONLY)
                found = await runtime.search(
                    query, filters=filters, limit=offset + limit, offset=0
                )
                ranked.extend((store, hit) for hit in found)
            hits = sorted(
                ranked,
                key=lambda item: (-item[1].score, str(item[0]), item[1].record.path),
            )
            return [
                WikiSearchHit(
                    path=hit.record.path,
                    context_id=store,
                    title=hit.record.title,
                    excerpt=memory_excerpt(hit.matched_lines),
                ).model_dump(mode="json")
                for store, hit in hits[offset : offset + limit]
            ]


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
