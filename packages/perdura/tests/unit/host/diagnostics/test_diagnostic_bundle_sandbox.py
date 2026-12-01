from __future__ import annotations

import json
from pathlib import Path

from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_diagnostic_bundle_sandbox,
)
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    sandbox_boot_path,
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


def _write_boot_state(runtime_dir: Path, task_id: str) -> None:
    boot_state_path = sandbox_boot_path(runtime_dir, task_id)
    boot_state_path.parent.mkdir(parents=True, exist_ok=True)
    boot_state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "task_id": task_id,
                "backend": "bwrap",
                "semantic_guarantees": ["filesystem_isolation"],
                "lifecycle_state": "connected",
                "spawn_status": "spawned",
                "handshake_status": "connected",
                "connection_deadline_seconds": 30.0,
                "cleanup_status": "not_started",
                "cleanup_deadline_seconds": 5.0,
                "bounded_durations_ms": {
                    "spawn": 12.0,
                    "connection_wait": 20.0,
                    "ready_wait": 0.0,
                },
                "compute_ceilings": {
                    "rlimit_as_mb": 0.0,
                    "rlimit_cpu_seconds": 3600,
                },
                "boot_error": None,
            }
        ),
        encoding="utf-8",
    )


def test_sandbox_collector_reads_profile_and_boot_state(
    tmp_path: Path,
) -> None:
    runtime_dir = context_runtime_artifacts_root(tmp_path, ContextId("job-1"))
    _write_profile(
        runtime_dir,
        derive_run_runtime_identity(ContextId("job-1"), RunId("t1"), 1),
        "# process_boundary=bwrap\n/usr/bin/bwrap\n--ro-bind\n/\n/\n--unshare-pid\n",
    )
    _write_boot_state(
        runtime_dir, derive_run_runtime_identity(ContextId("job-1"), RunId("t1"), 1)
    )

    result = collect_diagnostic_bundle_sandbox(
        store_root=tmp_path,
        context_id="job-1",
        run_id="t1",
        attempt=1,
    )

    assert _relative_paths(result) == {
        "profile",
        "boot_state",
    }
    assert result.warnings == ()

    profile_text = _payload(result, "profile").content.decode("utf-8")
    assert "process_boundary=bwrap" in profile_text
    assert "--ro-bind" in profile_text


def test_sandbox_collector_warns_when_artifacts_absent(
    tmp_path: Path,
) -> None:
    result = collect_diagnostic_bundle_sandbox(
        store_root=tmp_path,
        context_id="job-1",
        run_id="t1",
        attempt=1,
    )

    assert _relative_paths(result) == {
        "profile",
        "boot_state",
    }
    warning_codes = {warning.code for warning in result.warnings}
    assert "sandbox_profile_missing" in warning_codes
    assert "sandbox_boot_state_missing" in warning_codes
    assert b"No sandbox profile captured" in _payload(result, "profile").content


def test_sandbox_collector_warns_when_profile_missing_for_workdir(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "wd"
    workdir.mkdir(parents=True)

    result = collect_diagnostic_bundle_sandbox(
        store_root=tmp_path,
        context_id="job-1",
        run_id="t1",
        attempt=1,
    )

    assert any(warning.code == "sandbox_profile_missing" for warning in result.warnings)


def test_sandbox_collector_uses_native_runtime_artifacts_without_a_workdir_row(
    tmp_path: Path,
) -> None:
    job_id = "job-1"
    task_id = "task-pre-step"
    runtime_dir = context_runtime_artifacts_root(tmp_path, ContextId(job_id))
    runtime_dir.mkdir(parents=True)
    runtime_identity = derive_run_runtime_identity(ContextId(job_id), RunId(task_id), 1)
    _write_profile(runtime_dir, runtime_identity, "# process_boundary=seatbelt\n")
    boot_state = {
        "schema_version": 1,
        "task_id": runtime_identity,
        "backend": "seatbelt",
        "semantic_guarantees": ["filesystem_isolation"],
        "lifecycle_state": "closed",
        "spawn_status": "spawned",
        "handshake_status": "timed_out",
        "connection_deadline_seconds": 30.0,
        "cleanup_status": "succeeded",
        "cleanup_deadline_seconds": 5.0,
        "bounded_durations_ms": {
            "spawn": 12.0,
            "connection_wait": 30000.0,
            "ready_wait": 0.0,
        },
        "compute_ceilings": {"rlimit_as_mb": 0.0, "rlimit_cpu_seconds": 0},
        "boot_error": {
            "code": "sandbox_connection_timed_out",
            "location": "perdura.infra.runtime.sandbox.process.SandboxProcess.start",
            "reason": "CONNECTED deadline expired",
            "task_id": runtime_identity,
            "backend": "seatbelt",
            "lifecycle_state": "awaiting_connection",
            "expected_condition": "ROUTER receives one ZMQ CONNECTED before the deadline",
            "observed_condition": "deadline expired while child remained alive",
            "connection_deadline_seconds": 30.0,
            "cleanup_deadline_seconds": 5.0,
            "bounded_stderr": None,
            "child_returncode": None,
            "cleanup_failure": None,
        },
    }
    boot_state_path = sandbox_boot_path(runtime_dir, runtime_identity)
    boot_state_path.parent.mkdir(parents=True, exist_ok=True)
    boot_state_path.write_text(
        json.dumps(boot_state),
        encoding="utf-8",
    )

    result = collect_diagnostic_bundle_sandbox(
        store_root=tmp_path,
        context_id=job_id,
        run_id=task_id,
        attempt=1,
    )

    {warning.code for warning in result.warnings}
    assert "process_boundary=seatbelt" in _payload(result, "profile").content.decode(
        "utf-8"
    )
    collected_boot_state = json.loads(
        _payload(result, "boot_state").content.decode("utf-8")
    )
    # An older sandbox-boot file predates `landlock_outcome`; the collector's
    # schema round-trip fills it in as UNKNOWN rather than dropping the field
    # or silently inferring APPLIED/FAILED.
    assert collected_boot_state == {**boot_state, "landlock_outcome": "unknown"}
