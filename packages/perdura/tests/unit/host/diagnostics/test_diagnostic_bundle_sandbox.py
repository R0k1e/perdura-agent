from __future__ import annotations

from pathlib import Path

from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_diagnostic_bundle_sandbox,
)
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    sandbox_profile_path,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import ContextId, RunId


def _relative_paths(result) -> set[str]:
    return {payload.relative_path for payload in result.files}


def _payload(result, relative_path: str):
    return next(
        payload for payload in result.files if payload.relative_path == relative_path
    )


def _write_profile(runtime_dir: Path, task_id: str, body: str) -> None:
    profile_path = sandbox_profile_path(runtime_dir, task_id)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    profile_path.write_text(body, encoding="utf-8")


def test_sandbox_collector_reads_the_profile(
    tmp_path: Path,
) -> None:
    runtime_dir = context_runtime_artifacts_root(tmp_path, ContextId("job-1"))
    _write_profile(
        runtime_dir,
        derive_run_runtime_identity(ContextId("job-1"), RunId("t1"), 1),
        "# process_boundary=bwrap\n/usr/bin/bwrap\n--ro-bind\n/\n/\n--unshare-pid\n",
    )

    result = collect_diagnostic_bundle_sandbox(store_root=tmp_path, context_id="job-1")

    assert _relative_paths(result) == {"profile"}
    assert result.warnings == ()

    profile_text = _payload(result, "profile").content.decode("utf-8")
    assert "process_boundary=bwrap" in profile_text
    assert "--ro-bind" in profile_text


def test_sandbox_collector_warns_when_artifacts_absent(
    tmp_path: Path,
) -> None:
    result = collect_diagnostic_bundle_sandbox(store_root=tmp_path, context_id="job-1")

    assert _relative_paths(result) == {"profile"}
    warning_codes = {warning.code for warning in result.warnings}
    assert "sandbox_profile_missing" in warning_codes
    assert b"No sandbox profile captured" in _payload(result, "profile").content


def test_sandbox_collector_warns_when_profile_missing_for_workdir(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "wd"
    workdir.mkdir(parents=True)

    result = collect_diagnostic_bundle_sandbox(store_root=tmp_path, context_id="job-1")

    assert any(warning.code == "sandbox_profile_missing" for warning in result.warnings)
