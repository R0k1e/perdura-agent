"""A workspace write does not require an active WorkItem.

These drive the real patched `open`/`os.*`/`shutil.rmtree` an Agent's code
calls. Content grounding (an existing text file whose current bytes were not
shown) is a separate check and is not what these cases exercise. `me.taskdir`
and the runtime artifacts root stay writable through the same patched open.
"""

from __future__ import annotations

import builtins
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.entropy_surface import preserved_entropy_surface
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq


def _patch_config(workdir: Path, task_id: str) -> dict[str, object]:
    security_config = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security_config.rlimit_as_mb,
            rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId(task_id),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
        ),
        process_boundary_guarantees=(),
    )


@pytest.fixture
def agent_ctx(tmp_path: Path) -> Iterator[SandboxProcessContext]:
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("work-gate"),
        runtime_identity="sandbox-lease",
    )
    (tmp_path / ".perdura").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runtime").mkdir(parents=True, exist_ok=True)
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        install_patches(_patch_config(tmp_path, "work-gate"), ctx)
        ctx.begin_step_identity(
            step_id=StepId("step-1"),
            step_index=StepSeq(0),
            first_operation_ordinal=2,
        )
        try:
            yield ctx
        finally:
            restore_file_surface(originals)


def _writing(ctx: SandboxProcessContext) -> None:
    ctx.configure_grounded_write_grants(())
    ctx.configure_active_work_items(())
    ctx.in_agent_exec = True


def test_a_workspace_write_with_no_active_work_item_reaches_the_filesystem(
    tmp_path: Path, agent_ctx: SandboxProcessContext
) -> None:
    """Every mutating entrypoint lands with the live WorkItem set empty."""

    target = tmp_path / "admitted.txt"
    created = tmp_path / "created.txt"
    renamed = tmp_path / "renamed.txt"
    replaced = tmp_path / "replaced.txt"
    truncated = tmp_path / "truncated.txt"
    directory = tmp_path / "directory"
    directory.mkdir()
    tree = tmp_path / "tree"
    (tree / "leaf").mkdir(parents=True)
    _writing(agent_ctx)

    with builtins.open(target, "w", encoding="utf-8") as stream:
        stream.write("admitted")
    fd = os.open(created, os.O_CREAT | os.O_WRONLY, 0o644)
    os.close(fd)
    with builtins.open(truncated, "w", encoding="utf-8") as stream:
        stream.write("stale")
    os.truncate(truncated, 0)
    os.replace(target, replaced)
    os.rename(created, renamed)
    os.unlink(renamed)
    os.rmdir(directory)
    shutil.rmtree(tree)

    assert replaced.read_text(encoding="utf-8") == "admitted"
    assert truncated.read_text(encoding="utf-8") == ""
    assert not renamed.exists()
    assert not directory.exists()
    assert not tree.exists()


def test_private_and_runtime_artifact_roots_stay_writable(
    agent_ctx: SandboxProcessContext,
) -> None:
    """Those roots stay writable because confinement admits them, not a waiver."""

    _writing(agent_ctx)

    for root in (Path(agent_ctx.private_root), Path(agent_ctx.runtime_artifacts_root)):
        excluded = root / "still-writable.txt"
        with builtins.open(excluded, "w", encoding="utf-8") as stream:
            stream.write("stays")
        assert excluded.read_text(encoding="utf-8") == "stays"
