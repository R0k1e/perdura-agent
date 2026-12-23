"""A sandbox refusal names what to do instead, so no call is wasted guessing."""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox.code_run_flow import failure_detail
from perdura.infra.runtime.sandbox.patches import (
    PROCESS_CREATION_REFUSAL,
    code_run_file_check,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId

_FILENAME = "<code-run>"


def test_a_refused_process_names_the_shell_session_calls() -> None:
    assert "session = await shell.new_session()" in PROCESS_CREATION_REFUSAL
    assert "await session.spawn([...])" in PROCESS_CREATION_REFUSAL


@pytest.mark.parametrize("source", ("return 1", "if True:\n    return"))
def test_a_top_level_return_says_to_leave_the_value_last(source: str) -> None:
    with pytest.raises(SyntaxError) as refused:
        compile(source, _FILENAME, "exec")
    assert "last expression" in failure_detail(refused.value, _FILENAME)


def test_a_syntax_error_of_other_text_gets_no_remedy() -> None:
    with pytest.raises(SyntaxError) as refused:
        compile("return 1", "<generated>", "exec")
    assert "last expression" not in failure_detail(refused.value, _FILENAME)


def _patch_config(workdir: Path) -> dict[str, object]:
    security = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security.rlimit_as_mb,
            rlimit_cpu_seconds=security.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            file_excluded_roots=(str(workdir / "private"),),
            file_protected_write_roots=(str(workdir / "protected"),),
        ),
        process_boundary_guarantees=(),
    )


@pytest.mark.parametrize("is_write", (False, True), ids=("read", "write"))
def test_a_host_storage_refusal_says_no_path_reaches_it(
    tmp_path: Path, is_write: bool
) -> None:
    workdir = tmp_path.resolve()
    config = _patch_config(workdir)
    check = code_run_file_check(config, {**config, "reason": "A narrower request"})
    with pytest.raises(PermissionError) as private:
        check(workdir / "private" / "store.db", is_write=is_write)
    assert "No path or grant reaches it" in str(private.value)
    assert "me.history" in str(private.value)
    with pytest.raises(PermissionError) as protected:
        check(workdir / "protected" / "store.db", is_write=True)
    assert "No path or grant makes it writable" in str(protected.value)
