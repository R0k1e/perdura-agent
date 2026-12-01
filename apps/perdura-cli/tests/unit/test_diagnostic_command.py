from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from perdura import __main__ as cli_entrypoint
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.tool.availability import AgentRole
from perdura.cli.composition.diagnostic import run_diagnose
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
    iter_context_roots,
)
from perdura.infra.persistence.context.layout import context_runtime_artifacts_root
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.termination import CoreDump, core_dump_path
from perdura.primitive.identities import ContextId, RunId, StepSeq
from unit.host.diagnostics.diagnostic_bundle_fixtures import (
    replace_seeded_context_store,
    seed_canonical_context_tree,
    seed_message_log,
)


def _stderr_payload(captured: str) -> dict[str, object]:
    payloads = [
        json.loads(line)
        for line in captured.splitlines()
        if line.startswith("{") and line.endswith("}")
    ]
    assert len(payloads) == 1
    return payloads[0]


def test_cli_diagnosis_reads_the_selected_context(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / "instance"))
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")

    job_exit_code = run_diagnose(
        paths=paths,
        context_id="job-1",
        output=tmp_path / "job.zip",
    )

    assert job_exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["error_code"] == "context_root_missing"


def test_cli_success_receipt_is_stdout_only(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    instance_dir = tmp_path / "instance"
    output = tmp_path / "diagnosis.zip"
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(instance_dir))
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=instance_dir)

    exit_code = run_diagnose(
        paths=paths,
        context_id=None,
        output=output,
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {"output": str(output)}


def test_diagnose_writes_public_redacted_zip_contract(tmp_path, capsys):
    store_root = tmp_path / "instance"
    output = tmp_path / "diagnosis.zip"
    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(store_root),
                "export",
                "diagnose",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    assert output.read_bytes().startswith(b"PK")


def test_diagnose_exports_recorded_installation_and_health_evidence(
    tmp_path, monkeypatch, capsys
):
    store_root = tmp_path / "instance"
    store_root.mkdir()
    monkeypatch.setenv("SUPPORT_TEST_SECRET", "installation-secret-7e89")
    (store_root / "runtime_status.json").write_text(
        json.dumps(
            {"failure": "runtime-check-failed", "token": "installation-secret-7e89"}
        )
    )
    (store_root / "health_report.json").write_text(
        json.dumps({"failure": "health-check-failed"})
    )
    (store_root / "install_diagnostics.log").write_text(
        "installation-check-failed installation-secret-7e89\n"
    )
    output = tmp_path / "diagnosis.zip"

    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(store_root),
                "export",
                "diagnose",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        runtime = json.loads(archive.read("runtime_status.json"))
        health = json.loads(archive.read("health_report.json"))
        install = archive.read("install_diagnostics.log").decode()
        manifest = json.loads(archive.read("manifest.json"))
    assert runtime == {
        "failure": "runtime-check-failed",
        "token": "<redacted:credential>",
    }

    assert health == {"failure": "health-check-failed"}
    assert install == "installation-check-failed <secret:SUPPORT_TEST_SECRET>\n"
    statuses = {
        entry["relative_path"]: entry["truncation_status"]
        for entry in manifest["files"]
    }
    assert {
        name: statuses[name]
        for name in (
            "runtime_status.json",
            "health_report.json",
            "install_diagnostics.log",
        )
    } == {
        "runtime_status.json": "not_truncated",
        "health_report.json": "not_truncated",
        "install_diagnostics.log": "not_truncated",
    }


def test_diagnose_keeps_message_order_and_newest_utf8_log_tail(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "instance"
    for context_id in ("context-a", "context-b"):
        seed_message_log(
            root, context_id=context_id, run_ids=("run-a", "run-b"), goal=context_id
        )
    log_root = root / "_instance" / "logs"
    log_root.mkdir(parents=True)
    log_limit = 32 * 1024 * 1024
    with ZipFile(
        log_root / "host.2026-10-26.log.zip", "w", compression=ZIP_DEFLATED
    ) as rotated:
        rotated.writestr("host.log", "old observation\n" * (log_limit // 16 + 1))
    newest = "newest observation ☕\n" * 40
    (log_root / "host.log").write_text(newest)
    expected = [
        {
            "context_id": str(reader.read_state().record.context_id),
            "message": record.model_dump(mode="json"),
        }
        for context_root in iter_context_roots(root)
        for reader in (SqliteDiagnosticsMessageLogReader(context_root / "domain.db"),)
        for record in reader.iter_records()
    ]
    output = tmp_path / "diagnose.zip"
    assert (
        cli_entrypoint.main(
            ["--instance", str(root), "export", "diagnose", "--output", str(output)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        messages = [
            json.loads(line) for line in archive.read("messages.jsonl").splitlines()
        ]
        log = archive.read("host.log")
        manifest = json.loads(archive.read("manifest.json"))
    assert messages == expected
    assert log.decode().endswith(newest)
    assert len(log) <= log_limit
    log_entry = next(
        entry for entry in manifest["files"] if entry["relative_path"] == "host.log"
    )
    assert log_entry["truncation_status"] == "truncated"
    assert log_entry["byte_size"] == len(log)


def test_diagnose_reports_oversized_and_malformed_installation_json(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "instance"
    root.mkdir()
    (root / "runtime_status.json").write_text(
        json.dumps({"details": "large" * (1024 * 1024 // 5 + 1)})
    )
    (root / "health_report.json").write_text("incomplete health report {")
    output = tmp_path / "diagnose.zip"
    assert (
        cli_entrypoint.main(
            ["--instance", str(root), "export", "diagnose", "--output", str(output)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        runtime = json.loads(archive.read("runtime_status.json"))
        health = json.loads(archive.read("health_report.json"))
        manifest = json.loads(archive.read("manifest.json"))
    assert runtime["collection_status"] == "truncated"
    assert health == {
        "collection_status": "invalid_json",
        "source_text": "incomplete health report {",
    }
    statuses = {
        entry["relative_path"]: entry["truncation_status"]
        for entry in manifest["files"]
    }
    assert statuses["runtime_status.json"] == "truncated"
    assert statuses["health_report.json"] == "not_truncated"


def test_diagnose_redacts_credentials_before_wrapping_incomplete_reports(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "instance"
    root.mkdir()
    secret = "unregistered-projection-secret"  # pragma: allowlist secret
    (root / "health_report.json").write_text(json.dumps({"api_key": secret})[:-1])
    (root / "runtime_status.json").write_text(
        json.dumps({"api_key": secret, "padding": "x" * (1024 * 1024 + 512)})
    )
    output = tmp_path / "diagnose.zip"
    assert (
        cli_entrypoint.main(
            ["--instance", str(root), "export", "diagnose", "--output", str(output)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        health = json.loads(archive.read("health_report.json"))
        runtime = json.loads(archive.read("runtime_status.json"))
    assert health == {
        "collection_status": "invalid_json",
        "source_text": '{"api_key": "<redacted:credential>"',
    }
    assert runtime["collection_status"] == "truncated"
    assert runtime["retained_excerpt"].startswith(
        '{"api_key": "<redacted:credential>", "padding": "'
    )


def test_diagnose_redacts_a_credential_cut_by_the_report_limit(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "instance"
    root.mkdir()
    (root / "runtime_status.json").write_text(
        json.dumps(
            {
                "api_key": "unregistered-secret"  # pragma: allowlist secret
                * (1024 * 1024 // 19 + 40)
            }
        )
    )
    output = tmp_path / "diagnose.zip"
    assert (
        cli_entrypoint.main(
            ["--instance", str(root), "export", "diagnose", "--output", str(output)]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    with ZipFile(output) as archive:
        runtime = json.loads(archive.read("runtime_status.json"))
    assert runtime["retained_excerpt"] == '{"api_key": "<redacted:credential>"'


def test_diagnose_public_boundary_keeps_jsonl_valid_after_redaction(tmp_path, capsys):
    store_root = tmp_path / "instance"
    context_id, run_id = ContextId("logical/context"), RunId("same-run")
    goal = r"browser_session=\"step-1\""
    seed_message_log(
        store_root, context_id=str(context_id), run_id=str(run_id), goal=goal
    )
    identity = derive_run_runtime_identity(context_id, run_id, 1)
    runtime_root = context_runtime_artifacts_root(store_root, context_id)
    runtime_root.mkdir(parents=True, exist_ok=True)
    for selected_identity, marker in [
        (identity, "selected-attempt"),
        (derive_run_runtime_identity(context_id, run_id, 2), "unrecorded-attempt"),
    ]:
        core_dump_path(runtime_root, selected_identity).parent.mkdir(parents=True)
        dump = CoreDump(
            run_id=run_id,
            exit_signal=AgentSignal.SIGABRT,
            step_seq=StepSeq(0),
            reason=marker,
            traceback=None,
            locals_snapshot={},
            last_syscalls=(),
            timestamp=1.0,
        )
        core_dump_path(runtime_root, selected_identity).write_text(
            dump.model_dump_json()
        )
    output = tmp_path / "diagnosis.zip"
    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(store_root),
                "export",
                "diagnose",
                "--context-id",
                str(context_id),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {"output": str(output)}
    with ZipFile(output) as archive:
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]
        manifest = json.loads(archive.read("manifest.json"))
        dumps = json.loads(archive.read("core-dumps.json"))
    assert messages
    assert manifest["context_id"] == str(context_id)
    assert manifest["scope"] == "context"
    assert [item["dump"]["reason"] for item in dumps["core_dumps"]] == [
        "selected-attempt"
    ]


def test_public_diagnose_reports_selector_exit_codes(tmp_path, capsys):
    root = ["--instance", str(tmp_path / "instance"), "export", "diagnose"]
    assert cli_entrypoint.main([*root, "--run-id", "orphan"]) == 2
    capsys.readouterr()
    assert (
        cli_entrypoint.main(
            [
                *root,
                "--context-id",
                "missing",
                "--output",
                str(tmp_path / "missing.zip"),
            ]
        )
        == 1
    )
    assert json.loads(capsys.readouterr().err)["error_code"] == "context_root_missing"


def test_subtree_export_keeps_failed_descendants_and_excludes_sibling(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    store_root = tmp_path / "instance"
    secret = "subtree-diagnosis-secret"  # pragma: allowlist secret
    tree = seed_canonical_context_tree(store_root, failure_summary=secret)
    exact = tmp_path / "exact.zip"
    root_args = ["--instance", str(store_root), "export", "diagnose"]

    assert (
        cli_entrypoint.main(
            [*root_args, "--context-id", tree.root, "--output", str(exact)]
        )
        == 0
    )
    capsys.readouterr()
    with ZipFile(exact) as archive:
        exact_messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]
        exact_manifest = json.loads(archive.read("manifest.json"))
    assert {item["context_id"] for item in exact_messages} == {tree.root}
    assert exact_manifest["scope"] == "context"
    assert exact_manifest["selection"] is None
    assert exact_manifest["evidence_status"] == "complete"

    monkeypatch.setenv("PERDURA_DIAG_SECRET_TOKEN", secret)
    output = tmp_path / "subtree.zip"
    assert (
        cli_entrypoint.main(
            [
                *root_args,
                "--context-id",
                tree.root,
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"output": str(output)}
    published = output.read_bytes()
    with ZipFile(output) as archive:
        rendered = b"\n".join(archive.read(name) for name in archive.namelist())
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]
        manifest = json.loads(archive.read("manifest.json"))
    assert {item["context_id"] for item in messages} == {
        tree.root,
        tree.failed_child,
        tree.closed_child,
        tree.grandchild,
    }
    assert manifest["scope"] == "subtree"
    assert manifest["context_id"] == tree.root
    assert manifest["run_id"] is None
    assert manifest["evidence_status"] == "partial"
    selection = manifest["selection"]
    assert selection["root_context_id"] == tree.root
    members = selection["members"]
    assert [member["context_id"] for member in members] == [
        tree.root,
        tree.failed_child,
        tree.grandchild,
        tree.closed_child,
        tree.missing_child,
        tree.corrupt_child,
    ]
    by_id = {member["context_id"]: member for member in members}
    assert by_id[tree.root]["parent_context_id"] == tree.personal
    assert by_id[tree.failed_child]["parent_context_id"] == tree.root
    assert by_id[tree.grandchild]["parent_context_id"] == tree.failed_child
    assert by_id[tree.grandchild]["store_readable"] is True
    assert by_id[tree.closed_child]["parent_context_id"] == tree.root
    assert by_id[tree.failed_child]["store_readable"] is True
    assert by_id[tree.closed_child]["store_readable"] is True
    assert by_id[tree.missing_child]["store_readable"] is False
    assert by_id[tree.missing_child]["parent_context_id"] == tree.root
    assert by_id[tree.corrupt_child]["store_readable"] is False
    assert by_id[tree.corrupt_child]["parent_context_id"] == tree.root
    assert tree.sibling not in by_id
    codes = {item["code"] for item in manifest["collector_diagnostics"]}
    assert {
        "descendant_context_root_missing",
        "descendant_message_log_unreadable",
        "incomplete_evidence",
    } <= codes
    assert secret.encode() not in rendered
    assert b"<secret:PERDURA_DIAG_SECRET_TOKEN>" in rendered
    assert b"sandbox_failed" in rendered
    assert tree.operation_id.encode() in rendered
    assert tree.wait_message_id.encode() in rendered
    assert tree.awaited_message_id.encode() in rendered
    assert tree.failure_message_id.encode() in rendered
    assert tree.grandchild_run_id.encode() in rendered
    assert b"context.closed" in rendered
    assert f'"context_id":"{tree.sibling}"'.encode() not in rendered

    assert (
        cli_entrypoint.main(
            [
                *root_args,
                "--context-id",
                tree.root,
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert (
        _stderr_payload(capsys.readouterr().err)["error_code"] == "bundle_write_failed"
    )
    assert output.read_bytes() == published

    seed_message_log(store_root, context_id="stranger", run_id="stranger-run")
    stranger = tmp_path / "stranger.zip"
    assert (
        cli_entrypoint.main(
            [
                *root_args,
                "--context-id",
                "stranger",
                "--include-descendants",
                "--output",
                str(stranger),
            ]
        )
        == 1
    )
    assert (
        _stderr_payload(capsys.readouterr().err)["error_code"]
        == "context_not_in_directory"
    )
    with ZipFile(stranger) as archive:
        assert "messages.jsonl" not in archive.namelist()
        stranger_manifest = json.loads(archive.read("manifest.json"))
    assert stranger_manifest["evidence_status"] == "partial"
    assert stranger_manifest["scope"] == "subtree"


def test_subtree_export_omits_a_store_that_disagrees_with_its_directory(
    tmp_path: Path, capsys
) -> None:
    store_root = tmp_path / "instance"
    tree = seed_canonical_context_tree(store_root)
    replace_seeded_context_store(
        store_root,
        context_id=tree.failed_child,
        run_id="provision-mismatch-run",
        parent_context_id=tree.root,
        provisioning_message_id="not-the-directory-provision",
        layer=AgentRole.CHILD,
        ancestors=(
            (tree.personal, None, AgentRole.PERSONAL),
            (tree.root, tree.personal, AgentRole.WORKSPACE),
        ),
    )
    replace_seeded_context_store(
        store_root,
        context_id=tree.closed_child,
        run_id="parent-mismatch-run",
        parent_context_id=tree.sibling,
        provisioning_message_id=f"provision-{tree.closed_child}",
        layer=AgentRole.CHILD,
        ancestors=(
            (tree.personal, None, AgentRole.PERSONAL),
            (tree.sibling, tree.personal, AgentRole.WORKSPACE),
        ),
    )
    root_args = ["--instance", str(store_root), "export", "diagnose"]
    exact = tmp_path / "exact-mismatch.zip"
    assert (
        cli_entrypoint.main(
            [*root_args, "--context-id", tree.failed_child, "--output", str(exact)]
        )
        == 0
    )
    capsys.readouterr()
    with ZipFile(exact) as archive:
        exact_rendered = b"\n".join(archive.read(name) for name in archive.namelist())
        exact_manifest = json.loads(archive.read("manifest.json"))
    assert b"provision-mismatch-run" in exact_rendered
    assert exact_manifest["scope"] == "context"
    assert exact_manifest["selection"] is None
    assert exact_manifest["evidence_status"] == "complete"

    output = tmp_path / "mismatch.zip"
    assert (
        cli_entrypoint.main(
            [
                *root_args,
                "--context-id",
                tree.root,
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    capsys.readouterr()
    with ZipFile(output) as archive:
        rendered = b"\n".join(archive.read(name) for name in archive.namelist())
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]
        manifest = json.loads(archive.read("manifest.json"))
    assert {item["context_id"] for item in messages} == {tree.root, tree.grandchild}
    assert b"provision-mismatch-run" not in rendered
    assert b"parent-mismatch-run" not in rendered
    assert tree.grandchild_run_id.encode() in rendered
    assert f'"context_id":"{tree.sibling}"'.encode() not in rendered
    assert manifest["evidence_status"] == "partial"
    by_id = {
        member["context_id"]: member for member in manifest["selection"]["members"]
    }
    assert by_id[tree.failed_child]["store_readable"] is False
    assert by_id[tree.failed_child]["parent_context_id"] == tree.root
    assert by_id[tree.closed_child]["store_readable"] is False
    assert by_id[tree.closed_child]["parent_context_id"] == tree.root
    assert by_id[tree.grandchild]["store_readable"] is True
    assert by_id[tree.grandchild]["parent_context_id"] == tree.failed_child
    assert tree.sibling not in by_id

    replace_seeded_context_store(
        store_root,
        context_id=tree.root,
        run_id="root-mismatch-run",
        parent_context_id=tree.personal,
        provisioning_message_id="not-the-root-provision",
        layer=AgentRole.WORKSPACE,
        ancestors=((tree.personal, None, AgentRole.PERSONAL),),
    )
    root_mismatch = tmp_path / "root-mismatch.zip"
    assert (
        cli_entrypoint.main(
            [
                *root_args,
                "--context-id",
                tree.root,
                "--include-descendants",
                "--output",
                str(root_mismatch),
            ]
        )
        == 1
    )
    assert _stderr_payload(capsys.readouterr().err)["error_code"] == (
        "message_log_unreadable"
    )
    with ZipFile(root_mismatch) as archive:
        assert "messages.jsonl" not in archive.namelist()
        failed = json.loads(archive.read("manifest.json"))
    assert failed["scope"] == "subtree"
    assert failed["context_id"] == tree.root
    assert failed["error_code"] == "message_log_unreadable"
    assert failed["evidence_status"] == "partial"
