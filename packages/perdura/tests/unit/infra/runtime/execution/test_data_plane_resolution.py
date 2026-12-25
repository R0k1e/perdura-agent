"""Declared data-plane surfaces resolve live, capped, contained and in order."""

from __future__ import annotations

from pathlib import Path

import pytest
from loguru import logger
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSectionKind,
    SectionPlacement,
)
from perdura.abi.plugin.data_plane import (
    DataPlaneContentPath,
    DataPlaneContentRoot,
    DataPlanePathsSource,
    DataPlaneResidentContentRequest,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneProviderBinding,
    DataPlaneSurfaceBinding,
    OwnedDataPlaneSurfaceBinding,
)
from perdura.infra.runtime.execution.data_plane_resolution import (
    MAX_RESIDENT_FILE_BYTES,
    resolve_data_plane_content,
)
from perdura.primitive.identities import ContextId, RunId

pytestmark = pytest.mark.anyio

_CONTEXT_ID = ContextId("ctx-data-plane")
_RUN_ID = RunId("run-data-plane")


def _paths_declaration(
    *,
    owner: str = "demo-plugin",
    kind: AgentDataPlaneSectionKind = AgentDataPlaneSectionKind.INSTRUCTIONS,
    title: str = "Demo Notes",
    paths: tuple[DataPlaneContentPath, ...],
    placement: SectionPlacement = SectionPlacement.DEFINITION,
) -> OwnedDataPlaneSurfaceBinding:
    return OwnedDataPlaneSurfaceBinding(
        owner=owner,
        declaration=DataPlaneSurfaceBinding(
            section_kind=kind,
            title=title,
            placement=placement,
            source=DataPlanePathsSource(paths=paths),
        ),
    )


def _provider_declaration(
    provider,
    *,
    owner: str = "demo-plugin",
    kind: AgentDataPlaneSectionKind = AgentDataPlaneSectionKind.MEMORY_INDEX,
    title: str = "Demo Provider",
    placement: SectionPlacement = SectionPlacement.STATE,
) -> OwnedDataPlaneSurfaceBinding:
    return OwnedDataPlaneSurfaceBinding(
        owner=owner,
        declaration=DataPlaneSurfaceBinding(
            section_kind=kind,
            title=title,
            placement=placement,
            source=DataPlaneProviderBinding(provider=provider),
        ),
    )


async def test_an_absent_declared_file_contributes_nothing(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    declaration = _paths_declaration(
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR,
                relative_path="missing.md",
            ),
        )
    )

    resolved = await resolve_data_plane_content(
        (declaration,),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert resolved.contributions == ()
    assert resolved.instruction_files == ()


async def test_an_oversized_declared_file_is_capped_and_says_so(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    big = workdir / "large.md"
    big.write_text("A" * (MAX_RESIDENT_FILE_BYTES + 4096), encoding="utf-8")
    declaration = _paths_declaration(
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR,
                relative_path="large.md",
            ),
        )
    )

    resolved = await resolve_data_plane_content(
        (declaration,),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert len(resolved.contributions) == 1
    body = resolved.contributions[0].body
    assert f"show(path={str(big.resolve())!r})" in body
    assert len(body) < len(big.read_text(encoding="utf-8"))


async def test_two_declarations_sharing_one_kind_both_render(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    (workdir / "first.md").write_text("first-body", encoding="utf-8")
    (workdir / "second.md").write_text("second-body", encoding="utf-8")
    first = _paths_declaration(
        owner="plugin-a",
        title="First",
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR, relative_path="first.md"
            ),
        ),
    )
    second = _paths_declaration(
        owner="plugin-b",
        title="Second",
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR, relative_path="second.md"
            ),
        ),
    )

    resolved = await resolve_data_plane_content(
        (first, second),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert [(c.owner, c.title, c.body) for c in resolved.contributions] == [
        ("plugin-a", "First", "first-body"),
        ("plugin-b", "Second", "second-body"),
    ]


async def test_a_declared_path_escaping_its_root_is_refused_naming_path_and_owner(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside.md"
    shared.mkdir()
    workdir.mkdir()
    outside.write_text("secret outside content", encoding="utf-8")
    escape_link = workdir / "escape.md"
    escape_link.symlink_to(outside)
    declaration = _paths_declaration(
        owner="escaping-plugin",
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR,
                relative_path="escape.md",
            ),
        ),
    )
    warnings: list[str] = []
    sink_id = logger.add(
        lambda message: warnings.append(str(message)),
        level="WARNING",
        format="{message}",
    )
    try:
        resolved = await resolve_data_plane_content(
            (declaration,),
            context_shared_root=shared,
            run_workdir_root=workdir,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
        )
    finally:
        logger.remove(sink_id)

    assert resolved.contributions == ()
    assert resolved.instruction_files == ()
    assert any(
        "escaping-plugin" in line
        and "escape.md" in line
        and str(outside.resolve()) in line
        for line in warnings
    )


async def test_a_provider_that_raises_fails_the_step_assembly(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()

    async def broken_provider(_request: DataPlaneResidentContentRequest) -> str | None:
        raise RuntimeError("provider exploded")

    with pytest.raises(RuntimeError, match="provider exploded"):
        await resolve_data_plane_content(
            (_provider_declaration(broken_provider),),
            context_shared_root=shared,
            run_workdir_root=workdir,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
        )


async def test_a_provider_returning_none_renders_no_section(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()

    async def quiet_provider(_request: DataPlaneResidentContentRequest) -> str | None:
        return None

    resolved = await resolve_data_plane_content(
        (_provider_declaration(quiet_provider),),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert resolved.contributions == ()
    assert resolved.instruction_files == ()


async def test_a_provider_is_asked_for_the_context_and_run_it_answers_for(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    seen: list[DataPlaneResidentContentRequest] = []

    async def recording_provider(
        request: DataPlaneResidentContentRequest,
    ) -> str | None:
        seen.append(request)
        return "provider-output"

    resolved = await resolve_data_plane_content(
        (_provider_declaration(recording_provider),),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert seen == [
        DataPlaneResidentContentRequest(context_id=_CONTEXT_ID, run_id=_RUN_ID)
    ]
    assert len(resolved.contributions) == 1
    assert resolved.contributions[0].body == "provider-output"


async def test_instruction_files_carry_every_paths_declaration(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    shared_guide = shared / "AGENTS.md"
    shared_guide.write_text("shared-guide", encoding="utf-8")
    notes_dir = workdir / "notes"
    (notes_dir / "nested").mkdir(parents=True)
    note_a = notes_dir / "a.md"
    note_b = notes_dir / "nested" / "b.md"
    note_a.write_text("note-a", encoding="utf-8")
    note_b.write_text("note-b", encoding="utf-8")

    instructions_decl = _paths_declaration(
        owner="host",
        kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
        title="Instructions",
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.CONTEXT_SHARED, relative_path="AGENTS.md"
            ),
        ),
    )
    notes_decl = _paths_declaration(
        owner="notes-plugin",
        kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
        title="Notes",
        placement=SectionPlacement.STATE,
        paths=(
            DataPlaneContentPath(
                root=DataPlaneContentRoot.RUN_WORKDIR, relative_path="notes"
            ),
        ),
    )

    resolved = await resolve_data_plane_content(
        (instructions_decl, notes_decl),
        context_shared_root=shared,
        run_workdir_root=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
    )

    assert [entry.path for entry in resolved.instruction_files] == [
        str(shared_guide.resolve()),
        str(note_a.resolve()),
        str(note_b.resolve()),
    ]
    assert [entry.text for entry in resolved.instruction_files] == [
        "shared-guide",
        "note-a",
        "note-b",
    ]
