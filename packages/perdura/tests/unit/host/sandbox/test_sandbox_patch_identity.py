from __future__ import annotations

import builtins
from pathlib import Path

import pytest
from helpers.entropy_surface import (
    preserved_entropy_surface,
)
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox import patches
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL


def _patch_config(workdir: Path, run_id: str) -> dict[str, object]:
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
        context_id=ContextId("context-stable"),
        run_id=RunId(run_id),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
            runtime_ro_paths=(str((workdir / "inputs").resolve()),),
        ),
        process_boundary_guarantees=(),
    )


def test_installed_file_boundary_keeps_nested_inputs_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the runtime scratch exception separate from confinement targets.
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir()
    monkeypatch.setattr(patches, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    delivered = inputs / "reference.txt"
    delivered.write_text("delivered", encoding="utf-8")
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context-stable"),
        run_id=RunId("run"),
        runtime_identity="lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        try:
            install_patches(_patch_config(tmp_path, "run"), ctx)
            ctx.begin_step_identity(
                step_id=StepId("step"),
                step_index=StepSeq(0),
                first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
            )
            ctx.in_agent_exec = True
            with builtins.open(delivered, encoding="utf-8") as stream:
                assert stream.read() == "delivered"
            with pytest.raises(PermissionError):
                builtins.open(delivered, "w", encoding="utf-8")
        finally:
            ctx.in_agent_exec = False
            restore_file_surface(originals)
    assert delivered.read_text(encoding="utf-8") == "delivered"
