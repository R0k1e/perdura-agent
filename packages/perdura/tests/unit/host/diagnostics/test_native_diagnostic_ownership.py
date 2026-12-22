"""Public diagnosis reads actual native owners from hashed placement."""

import json
from pathlib import Path

import pytest
from diagnostic_bundle_fixtures import seed_message_log
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.infra.diagnostics.bundle import build_diagnostic_bundle
from perdura.infra.diagnostics.diagnostic_bundle_sandbox import (
    collect_context_core_dumps,
    collect_diagnostic_bundle_sandbox,
)
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    sandbox_boot_path,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.termination import CoreDump, core_dump_path
from perdura.primitive.identities import ContextId, RunId


@pytest.mark.parametrize(
    "run_id", [RunId("first-execution"), RunId("recovered-execution")]
)
def test_execution_diagnosis_reads_its_real_context_and_boot(
    tmp_path: Path, run_id: RunId
):
    context_id = ContextId("logical/context")
    seed_message_log(tmp_path, context_id=str(context_id), run_id=str(run_id))
    identity = derive_run_runtime_identity(context_id, run_id, 1)
    root = context_runtime_artifacts_root(tmp_path, context_id)
    boot = sandbox_boot_path(root, identity)
    boot.parent.mkdir(parents=True)
    boot.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "task_id": identity,
                "backend": "bwrap",
                "semantic_guarantees": [],
                "lifecycle_state": "connected",
                "spawn_status": "spawned",
                "handshake_status": "connected",
                "connection_deadline_seconds": 30,
                "cleanup_status": "not_started",
                "cleanup_deadline_seconds": 5,
                "bounded_durations_ms": {},
                "compute_ceilings": {"rlimit_as_mb": 0, "rlimit_cpu_seconds": 0},
                "boot_error": None,
            }
        ),
        encoding="utf-8",
    )
    other_identity = derive_run_runtime_identity(context_id, run_id, 2)
    other = sandbox_boot_path(root, other_identity)
    other.parent.mkdir(parents=True)
    other.write_bytes(
        boot.read_bytes().replace(identity.encode(), other_identity.encode())
    )
    bundle = build_diagnostic_bundle(
        store_root=tmp_path, context_id=str(context_id), run_id=str(run_id)
    )
    evidence = json.loads(
        next(
            file.content
            for file in bundle.files
            if file.relative_path == "runtime-evidence.json"
        )
    )
    assert evidence["contexts"][0]["context_id"] == str(context_id)
    assert evidence["contexts"][0]["runs"][0]["sandbox_boot"]["task_id"] == identity


def test_global_diagnosis_keeps_same_run_ids_in_distinct_contexts(tmp_path):
    for identity in ("first/context", "other/context"):
        seed_message_log(tmp_path, context_id=identity, run_id="same-run")
    bundle = build_diagnostic_bundle(store_root=tmp_path)
    evidence = json.loads(
        next(
            file.content
            for file in bundle.files
            if file.relative_path == "runtime-evidence.json"
        )
    )
    assert {entry["context_id"] for entry in evidence["contexts"]} == {
        "first/context",
        "other/context",
    }
    assert [entry["runs"][0]["run_id"] for entry in evidence["contexts"]] == [
        "same-run",
        "same-run",
    ]


def test_a_never_started_run_does_not_borrow_a_residency(tmp_path):
    result = collect_diagnostic_bundle_sandbox(
        store_root=tmp_path, context_id="owner", run_id="run", attempt=None
    )
    boot = json.loads(
        next(
            file.content for file in result.files if file.relative_path == "boot_state"
        )
    )
    assert boot["available"] is False
    assert {warning.code for warning in result.warnings} == {
        "sandbox_profile_missing",
        "sandbox_boot_not_started",
    }


def _write_dump(root: Path, identity: str, dump: CoreDump) -> None:
    path = core_dump_path(root, identity)
    path.parent.mkdir(parents=True)
    path.write_text(dump.model_dump_json(), encoding="utf-8")


def _dump(context_id: str, code_run_id: str, reason: str) -> CoreDump:
    return CoreDump(
        context_id=ContextId(context_id),
        code_run_id=code_run_id,
        exit_signal=AgentSignal.SIGABRT,
        reason=reason,
        traceback=None,
        locals_snapshot={},
        last_syscalls=(),
        timestamp=0,
    )


def test_a_core_dump_is_selected_by_the_code_run_it_names(tmp_path):
    root = context_runtime_artifacts_root(tmp_path, ContextId("owner"))
    _write_dump(root, "code-first", _dump("owner", "r_selected", "selected"))
    _write_dump(root, "code-second", _dump("owner", "r_other", "other"))
    _write_dump(root, "code-foreign", _dump("elsewhere", "r_selected", "foreign"))

    dumps, warnings = collect_context_core_dumps(
        store_root=tmp_path, context_id="owner", code_run_ids={"r_selected"}
    )

    assert [dump.reason for dump in dumps] == ["selected"]
    assert [warning.code for warning in warnings] == ["agent_core_dump_invalid"]


def test_a_context_whose_code_never_died_has_no_core_dump(tmp_path):
    assert collect_context_core_dumps(
        store_root=tmp_path, context_id="owner", code_run_ids={"r_any"}
    ) == ((), ())
