"""The one function that admits a wiki path argument.

A document's name is the POSIX path of its markdown file inside its context_id,
ending in `.md`. Kernel access policy and the memory plugin both call
`admit_memory_path`; this module is the layer both may import.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.plugin.memory_provider import memory_document_under
from perdura.abi.tool.results import KernelError
from perdura.primitive.identities import ContextId

_MARKDOWN_SUFFIX = ".md"
INDEX_FILE_NAME = "index.md"
_TRAVERSAL_SEGMENTS = frozenset({"", ".", ".."})


class MemoryPathKind(StrEnum):
    """What an admitted path argument names inside its context_id."""

    DOCUMENT = "document"
    INDEX = "index"


@dataclass(frozen=True)
class AdmittedMemoryPath:
    """The context_id and name one wiki path argument addresses."""

    context_id: ContextId
    name: str
    kind: MemoryPathKind


class MemoryOwnerRequired(KernelError, ValueError):
    """A name or link target was stated without the context_id it lives in.

    Expected: the Agent is told the stores there are and that nothing was
    read or written. A context_id is never inferred for a name.
    """

    def __init__(self, *, operation: str, name: str, offered: tuple[str, ...]) -> None:
        self.name = name
        self.offered = offered
        super().__init__(
            f"memory_path.py:admit_memory_path: a memory name requires "
            f"owner; nothing was read or written; operation={operation!r} "
            f"name={name!r} stores={list(offered)!r}"
        )

    @property
    def agent_sentence(self) -> str:
        stores = " or ".join(f"'{context_id}'" for context_id in self.offered)
        either = "either " if len(self.offered) > 1 else ""
        return (
            "owner names which memory context_id a call addresses and is "
            f"{either}{stores}; nothing was read or written."
        )


class MemoryNameMissingSuffix(KernelError, ValueError):
    """A relative path did not end in `.md` and did not name a directory.

    Expected: the Agent is told the name that would have been accepted and
    that nothing was read or written.
    """

    def __init__(self, *, operation: str, stated: str, name: str) -> None:
        self.stated = stated
        self.name = name
        super().__init__(
            f"memory_path.py:admit_memory_path: a memory name ends in "
            f"{_MARKDOWN_SUFFIX!r}; nothing was read or written; "
            f"operation={operation!r} stated={stated!r} name={name!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            f"the name is {self.name}; a memory document's name ends in "
            f"{_MARKDOWN_SUFFIX}; nothing was read or written."
        )


class MemoryPathOutsideStores(KernelError, ValueError):
    """A call named an absolute Path that addresses nothing in a memory context_id.

    Expected: the Agent is told the path and that nothing was read or written.
    The Path lies under no context_id the Task reads, or is a context_id's
    root where one concept was to be named.
    """

    def __init__(self, *, operation: str, path: str, offered: tuple[str, ...]) -> None:
        self.path = path
        self.offered = offered
        super().__init__(
            f"memory_path.py:admit_memory_path: the absolute path names no "
            "location in a memory context_id this Task reads; nothing was read or "
            f"written; path={path!r} stores={list(offered)!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            f"{self.path} is not inside a memory context_id this Task reads. A "
            "wiki path is a name ending in .md, a link target /name, a search "
            "hit, or a Path of a file in a context_id; nothing was read or written."
        )


class MemoryOwnerMismatch(KernelError, ValueError):
    """A call stated one context_id beside a Path that lies under the other.

    Expected: the Agent is told both stores and that nothing was read or
    written. The stated context_id is checked rather than ignored, so a
    call never reaches a context_id other than the one it names.
    """

    def __init__(
        self, *, operation: str, path: str, stated: ContextId, holding: ContextId
    ) -> None:
        self.path = path
        self.stated = stated
        self.holding = holding
        super().__init__(
            f"memory_path.py:admit_memory_path: owner names another context_id "
            "than the path lies under; nothing was read or written; "
            f"path={path!r} stated={str(stated)!r} holding={str(holding)!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            f"owner='{self.stated!s}' was stated and this Path lies in the "
            f"'{self.holding!s}' context_id; a Path carries its context_id, so state "
            "that context_id or, where owner is optional, none; nothing was read "
            "or written."
        )


class MemoryPathInvalid(KernelError, ValueError):
    """A wiki path is absolute, empty or walks out with '.'/'..' segments.

    Expected: the Agent is told what a wiki path is and where paths come from.
    """

    def __init__(self, *, operation: str, path: str, reason: str) -> None:
        self.path = path
        super().__init__(f"memory_path.py:{operation}: {reason}; actual={path!r}")

    @property
    def agent_sentence(self) -> str:
        return (
            f"{self.path!r} is not a wiki path: a wiki path is relative to the "
            "store, ends in .md and has no empty, '.' or '..' segments; nothing "
            "was read or written. wiki.search(query) returns each concept's path."
        )


def document_name(path: str) -> str:
    """The context_id-relative name of one markdown file: POSIX, ending in `.md`."""

    trimmed = path.strip()
    if not trimmed or trimmed.startswith("/"):
        raise MemoryPathInvalid(
            operation="document_name",
            path=path,
            reason="a memory name has no leading slash and is not empty",
        )
    segments = trimmed.split("/")
    if any(segment in _TRAVERSAL_SEGMENTS for segment in segments):
        raise MemoryPathInvalid(
            operation="document_name",
            path=path,
            reason="a memory name must not contain empty, '.' or '..' segments",
        )
    if not trimmed.endswith(_MARKDOWN_SUFFIX) or trimmed == _MARKDOWN_SUFFIX:
        raise MemoryPathInvalid(
            operation="document_name",
            path=path,
            reason=f"a memory name ends in {_MARKDOWN_SUFFIX!r}",
        )
    return trimmed


def admit_memory_path(
    path: str,
    *,
    owner: ContextId | None,
    roots: Mapping[ContextId, Path],
    as_file: bool,
    operation: str,
) -> AdmittedMemoryPath:
    """The context_id and name a wiki path argument addresses.

    A name, a rooted link target, a hit's path with its owner, and an absolute
    Path under a bound context_id all yield the same pair. A relative path that
    does not end in `.md` and names no directory raises
    `MemoryNameMissingSuffix`.
    """

    offered = tuple(str(context_id) for context_id in roots)
    if as_file or _held_file_name(path, roots) is not None:
        return _admit_file_path(
            path, owner=owner, roots=roots, operation=operation, offered=offered
        )
    stated = path.strip()
    if stated.startswith("/"):
        stated = stated[1:]
    if stated.endswith("/") or stated == "":
        directory = stated.rstrip("/")
        if directory:
            segments = directory.split("/")
            if any(segment in _TRAVERSAL_SEGMENTS for segment in segments):
                raise MemoryPathInvalid(
                    operation="admit_memory_path",
                    path=path,
                    reason="a memory name must not contain empty, '.' or '..' segments",
                )
            name = f"{directory}/{INDEX_FILE_NAME}"
        else:
            name = INDEX_FILE_NAME
        return _admitted_in_scope(
            name,
            kind=MemoryPathKind.INDEX,
            owner=owner,
            operation=operation,
            offered=offered,
        )
    if not stated.endswith(_MARKDOWN_SUFFIX):
        name = f"{stated}{_MARKDOWN_SUFFIX}"
        raise MemoryNameMissingSuffix(operation=operation, stated=path, name=name)
    name = document_name(stated)
    kind = (
        MemoryPathKind.INDEX
        if PurePosixPath(name).name == INDEX_FILE_NAME
        else MemoryPathKind.DOCUMENT
    )
    return _admitted_in_scope(
        name, kind=kind, owner=owner, operation=operation, offered=offered
    )


def _held_file_name(path: str, roots: Mapping[ContextId, Path]) -> str | None:
    candidate = Path(path)
    if not candidate.is_absolute():
        return None
    held = memory_document_under(candidate, roots)
    if held is None:
        return None
    _store, relative = held
    return relative or None


def _admit_file_path(
    path: str,
    *,
    owner: ContextId | None,
    roots: Mapping[ContextId, Path],
    operation: str,
    offered: tuple[str, ...],
) -> AdmittedMemoryPath:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise MemoryPathOutsideStores(operation=operation, path=path, offered=offered)
    held = memory_document_under(candidate, roots)
    if held is None:
        raise MemoryPathOutsideStores(operation=operation, path=path, offered=offered)
    holding, relative = held
    if not relative:
        raise MemoryPathOutsideStores(operation=operation, path=path, offered=offered)
    if owner is not None and owner is not holding:
        raise MemoryOwnerMismatch(
            operation=operation, path=path, stated=owner, holding=holding
        )
    if relative.endswith(_MARKDOWN_SUFFIX):
        name = document_name(relative)
        kind = (
            MemoryPathKind.INDEX
            if PurePosixPath(name).name == INDEX_FILE_NAME
            else MemoryPathKind.DOCUMENT
        )
        return AdmittedMemoryPath(context_id=holding, name=name, kind=kind)
    segments = relative.split("/")
    if any(segment in _TRAVERSAL_SEGMENTS for segment in segments):
        raise OperationRefused(
            "A memory name must not contain empty, '.' or '..' segments.",
            details={"path": path},
        )
    return AdmittedMemoryPath(
        context_id=holding,
        name=f"{relative}/{INDEX_FILE_NAME}",
        kind=MemoryPathKind.INDEX,
    )


def _admitted_in_scope(
    name: str,
    *,
    kind: MemoryPathKind,
    owner: ContextId | None,
    operation: str,
    offered: tuple[str, ...],
) -> AdmittedMemoryPath:
    if owner is None:
        raise MemoryOwnerRequired(operation=operation, name=name, offered=offered)
    return AdmittedMemoryPath(context_id=owner, name=name, kind=kind)


__all__ = [
    "INDEX_FILE_NAME",
    "AdmittedMemoryPath",
    "MemoryNameMissingSuffix",
    "MemoryOwnerMismatch",
    "MemoryOwnerRequired",
    "MemoryPathInvalid",
    "MemoryPathKind",
    "MemoryPathOutsideStores",
    "admit_memory_path",
    "document_name",
]
