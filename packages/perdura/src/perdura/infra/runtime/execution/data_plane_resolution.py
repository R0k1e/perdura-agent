"""Resolve every declared data-plane surface into the Agent's resident content.

The one reader of declared resident content, and the one place the host's own
two contributions are declared: AGENTS.md as a paths declaration and the Memory
index as a provider declaration, both owned by `HOST_DATA_PLANE_OWNER` and both
resolved through the same loop a third-party declaration goes through.

Read live at every Step assembly and never cached: a file edited between two
Steps takes effect on the next one, and a file that disappears simply stops
contributing. Every file is capped at 16 KiB, with the omission line naming
``show(path=...)`` as where the rest is.

A declared path that names a directory expands to every file beneath it,
**recursively**, in sorted relative order. Recursion is the rule because a
declaration names a body of content rather than one level of it; sorting makes
the rendered block a function of the tree alone rather than of the filesystem's
iteration order.

A path that resolves outside the root it was declared against contributes
nothing and is logged. The declaration's own validator already refuses absolute
and `..` paths, but a symlink escapes what a string can be checked for, so
containment is decided on the resolved location.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from perdura.abi.execution.workdir import AGENT_INSTRUCTIONS_FILENAME
from perdura.abi.notice.agent_context import (
    AgentDataPlaneContribution,
    AgentDataPlaneSectionKind,
    SectionPlacement,
)
from perdura.abi.plugin.data_plane import (
    HOST_DATA_PLANE_OWNER,
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
    DataPlaneResidentContentProvider,
    DataPlaneResidentContentRequest,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneProviderBinding,
    DataPlaneSurfaceBinding,
    OwnedDataPlaneSurfaceBinding,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.execution.memory_filesystem import UnadoptableMemoryDirectory
from perdura.infra.runtime.execution.memory_runtimes import (
    BoundMemory,
    MemoryRuntimes,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardInstructionFile,
)
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.text import Keep, fold_text, whole_at

MAX_RESIDENT_FILE_BYTES = 16 * 1024


@dataclass(frozen=True)
class ResolvedDataPlaneContent:
    """One Step's resolved resident content, in declaration order.

    `instruction_files` carries every file every paths declaration was read
    from, which is what the Dashboard needs to open the source of a block of
    text; `contributions` carries what the Agent sees.
    """

    contributions: tuple[AgentDataPlaneContribution, ...]
    instruction_files: tuple[DashboardInstructionFile, ...]


@dataclass(frozen=True)
class MemoryIndexProvider:
    """Read the exact memory owners authorized for this Run."""

    memory: MemoryRuntimes

    async def __call__(self, request: DataPlaneResidentContentRequest) -> str | None:
        memory = self.memory.bound(context_id=request.context_id, run_id=request.run_id)
        return await _memory_index(memory)


@dataclass(frozen=True)
class InferenceMemoryIndexProvider:
    memory: BoundMemory | None

    async def __call__(self, request: DataPlaneResidentContentRequest) -> str | None:
        return await _memory_index(self.memory)


async def _memory_index(memory: BoundMemory | None) -> str | None:
    if memory is None:
        return None
    indexes: list[str] = []
    for index, runtime in enumerate(memory.runtimes.values()):
        title = "Primary memory" if index == 0 else "Shared memory"
        try:
            snapshot = await runtime.build_context_snapshot()
        except UnadoptableMemoryDirectory as refusal:
            # The Agent's own file write left the store unusable; it reads
            # why here and its next Step runs, rather than the Run failing.
            indexes.append(f"{title}\n{refusal}")
            continue
        if snapshot.prompt_text.strip():
            indexes.append(f"{title}\n{_without_frontmatter(snapshot.prompt_text)}")
    return "\n\n".join(indexes) or None


def _without_frontmatter(text: str) -> str:
    """An index is readable content; document metadata stays in the document."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[index + 1 :]).lstrip("\n")
    return text


def host_data_plane_declarations(
    memory: MemoryRuntimes,
) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
    return tuple(
        OwnedDataPlaneSurfaceBinding(owner=HOST_DATA_PLANE_OWNER, declaration=item)
        for item in _host_declarations(MemoryIndexProvider(memory))
    )


def inference_data_plane_declarations(
    memory: BoundMemory | None,
) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
    return tuple(
        OwnedDataPlaneSurfaceBinding(owner=HOST_DATA_PLANE_OWNER, declaration=item)
        for item in _host_declarations(InferenceMemoryIndexProvider(memory))
    )


def register_host_data_plane_declarations(
    registry: PluginRegistry,
    *,
    memory: MemoryRuntimes,
) -> None:
    """Declare the host's own resident content before any Plugin is loaded.

    Registration order is reading order, so registering here keeps AGENTS.md
    and the Memory index ahead of every third-party contribution.
    """

    for declaration in _host_declarations(MemoryIndexProvider(memory)):
        registry.register_data_plane_surface(declaration, owner=HOST_DATA_PLANE_OWNER)


def _shown_whole(path: str) -> str:
    return f"show(path={path!r})"


async def resolve_data_plane_content(
    declarations: tuple[OwnedDataPlaneSurfaceBinding, ...],
    *,
    context_shared_root: Path,
    run_workdir_root: Path,
    context_id: ContextId,
    run_id: RunId,
    continued_by: Callable[[str], str] = _shown_whole,
) -> ResolvedDataPlaneContent:
    """Read every declaration's content for one Step assembly, in order.

    A provider that raises fails the Step assembly it participates in; nothing
    here catches on its behalf. ``continued_by`` writes the call that reads the
    whole of a file too long to be resident.
    """

    roots: Mapping[DataPlaneContentRoot, Path] = {
        DataPlaneContentRoot.CONTEXT_SHARED: context_shared_root.resolve(),
        DataPlaneContentRoot.RUN_WORKDIR: run_workdir_root.resolve(),
    }
    request = DataPlaneResidentContentRequest(context_id=context_id, run_id=run_id)
    contributions: list[AgentDataPlaneContribution] = []
    instruction_files: list[DashboardInstructionFile] = []
    for owned in declarations:
        source = owned.declaration.source
        section_kind = (
            owned.declaration.section_kind.value
            if isinstance(owned.declaration.section_kind, AgentDataPlaneSectionKind)
            else owned.declaration.section_kind
        )
        if (
            isinstance(source, DataPlanePathsSource)
            and section_kind == AgentDataPlaneSectionKind.INSTRUCTIONS.value
        ):
            read_files = _read_declared_paths(
                source, roots=roots, owner=owned.owner, continued_by=continued_by
            )
            instruction_files.extend(read_files)
            for read_file in read_files:
                contributions.append(
                    AgentDataPlaneContribution(
                        kind=owned.declaration.section_kind,
                        title=owned.declaration.title,
                        owner=owned.owner,
                        body=read_file.text,
                        source=_resolved_file_source(Path(read_file.path), roots=roots),
                        scope=_resolved_file_scope(Path(read_file.path), roots=roots),
                        placement=owned.declaration.placement,
                    )
                )
            continue
        body, read_files = await _resolve_source(
            owned, roots=roots, request=request, continued_by=continued_by
        )
        instruction_files.extend(read_files)
        if not body:
            continue
        contributions.append(
            AgentDataPlaneContribution(
                kind=owned.declaration.section_kind,
                title=owned.declaration.title,
                owner=owned.owner,
                body=body,
                source="declared-provider",
                scope="task",
                placement=owned.declaration.placement,
            )
        )
    return ResolvedDataPlaneContent(
        contributions=tuple(contributions),
        instruction_files=tuple(instruction_files),
    )


def _resolved_file_scope(
    path: Path, *, roots: Mapping[DataPlaneContentRoot, Path]
) -> str:
    if path.is_relative_to(roots[DataPlaneContentRoot.CONTEXT_SHARED]):
        return "context"
    if path.is_relative_to(roots[DataPlaneContentRoot.RUN_WORKDIR]):
        return "run"
    raise ValueError(
        "data_plane_resolution: resolved instruction file is outside declared roots; "
        f"path={str(path)!r}"
    )


def _resolved_file_source(
    path: Path, *, roots: Mapping[DataPlaneContentRoot, Path]
) -> str:
    scope = _resolved_file_scope(path, roots=roots)
    root = (
        roots[DataPlaneContentRoot.CONTEXT_SHARED]
        if scope == "context"
        else roots[DataPlaneContentRoot.RUN_WORKDIR]
    )
    return f"{scope}:{path.relative_to(root).as_posix()}"


async def _resolve_source(
    owned: OwnedDataPlaneSurfaceBinding,
    *,
    roots: Mapping[DataPlaneContentRoot, Path],
    request: DataPlaneResidentContentRequest,
    continued_by: Callable[[str], str],
) -> tuple[str, tuple[DashboardInstructionFile, ...]]:
    source = owned.declaration.source
    if isinstance(source, DataPlanePathsSource):
        read_files = _read_declared_paths(
            source, roots=roots, owner=owned.owner, continued_by=continued_by
        )
        return "\n\n".join(file.text for file in read_files), read_files
    if isinstance(source, DataPlaneProviderBinding):
        produced = await source.provider(request)
        return "" if produced is None else produced, ()
    raise TypeError(
        "data_plane_resolution._resolve_source: unsupported content source; "
        f"owner={owned.owner!r} section_kind={owned.declaration.section_kind!r} "
        f"actual_type={type(source).__qualname__!r}"
    )


def _read_declared_paths(
    source: DataPlanePathsSource,
    *,
    roots: Mapping[DataPlaneContentRoot, Path],
    owner: str,
    continued_by: Callable[[str], str],
) -> tuple[DashboardInstructionFile, ...]:
    read_files: list[DashboardInstructionFile] = []
    for declared in source.paths:
        root = roots[declared.root]
        located = _contained(
            root / declared.relative_path, root=root, declared=declared, owner=owner
        )
        if located is None:
            continue
        for path in _expand(located):
            contained = _contained(path, root=root, declared=declared, owner=owner)
            if contained is None:
                continue
            read_files.append(
                DashboardInstructionFile(
                    path=str(contained),
                    text=_read_capped(contained, continued_by),
                )
            )
    return tuple(read_files)


def _contained(
    candidate: Path,
    *,
    root: Path,
    declared: DataPlaneContentPath,
    owner: str,
) -> Path | None:
    resolved = candidate.resolve()
    if resolved.is_relative_to(root):
        return resolved
    logger.warning(
        "Declared data-plane path resolves outside its root and contributes "
        "nothing | owner={} root={} root_path={} relative_path={!r} resolved={}",
        owner,
        declared.root.value,
        str(root),
        declared.relative_path,
        str(resolved),
    )
    return None


def _expand(path: Path) -> tuple[Path, ...]:
    if path.is_file():
        return (path,)
    if path.is_dir():
        return tuple(sorted(entry for entry in path.rglob("*") if entry.is_file()))
    return ()


def _read_capped(path: Path, continued_by: Callable[[str], str]) -> str:
    raw = path.read_bytes()
    if len(raw) <= MAX_RESIDENT_FILE_BYTES:
        return raw.decode("utf-8", errors="replace")
    kept = raw[:MAX_RESIDENT_FILE_BYTES].decode("utf-8", errors="replace")
    rest = raw[MAX_RESIDENT_FILE_BYTES:].decode("utf-8", errors="replace")
    return fold_text(
        kept + rest,
        limit=len(kept),
        keep=Keep.START,
        where=whole_at(continued_by(str(path))),
    ).text


def _host_declarations(
    provider: DataPlaneResidentContentProvider,
) -> tuple[DataPlaneSurfaceBinding, ...]:
    return (
        DataPlaneSurfaceBinding(
            section_kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
            title="Instructions",
            source=DataPlanePathsSource(
                # Job-shared before task, mirroring the .env autoload order:
                # the order the Agent reads them in is a property of this
                # declaration, not of the reader.
                paths=(
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.CONTEXT_SHARED,
                        relative_path=AGENT_INSTRUCTIONS_FILENAME,
                    ),
                    DataPlaneContentPath(
                        root=DataPlaneContentRoot.RUN_WORKDIR,
                        relative_path=AGENT_INSTRUCTIONS_FILENAME,
                    ),
                )
            ),
        ),
        DataPlaneSurfaceBinding(
            section_kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
            title="Memory Index",
            placement=SectionPlacement.STATE,
            source=DataPlaneProviderBinding(provider=provider),
        ),
    )


__all__ = [
    "MAX_RESIDENT_FILE_BYTES",
    "MemoryIndexProvider",
    "ResolvedDataPlaneContent",
    "register_host_data_plane_declarations",
    "resolve_data_plane_content",
]
