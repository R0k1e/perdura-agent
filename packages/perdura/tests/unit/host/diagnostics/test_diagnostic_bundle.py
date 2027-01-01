"""Behavior contract for the sole redacted diagnosis archive."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from diagnostic_bundle_fixtures import seed_message_log
from perdura.app.application_boundary import (
    UnavailableBoundaryError,
    boundary_error_from_exception,
)
from perdura.app.runtime_availability import DiagnosisUnavailableError
from perdura.infra.diagnostics.bundle import (
    DiagnosisScope,
    DiagnosticBundle,
    DiagnosticBundleError,
    DiagnosticBundleFile,
    DiagnosticContentType,
    DiagnosticSection,
    build_diagnostic_bundle,
    write_diagnostic_bundle,
    write_inference_diagnostic_bundle,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.primitive.identities import ContextId, InferenceAddress


def _read_json(path: Path, member: str) -> dict[str, object]:
    with ZipFile(path) as archive:
        return json.loads(archive.read(member).decode("utf-8"))


def test_diagnosis_export_preserves_an_existing_destination(tmp_path: Path) -> None:
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()
    output = tmp_path / "diagnosis.zip"
    output.write_bytes(b"existing operator artifact")

    with pytest.raises(DiagnosticBundleError, match="already exists"):
        write_diagnostic_bundle(
            build_diagnostic_bundle(store_root=instance_dir), output
        )

    assert output.read_bytes() == b"existing operator artifact"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "diagnosis.zip",
        "instance",
    ]


def test_global_diagnosis_writes_the_compact_versioned_zip_authority(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()
    output = tmp_path / "diagnosis.zip"

    bundle = build_diagnostic_bundle(store_root=instance_dir)
    written = write_diagnostic_bundle(bundle, output)

    assert written == output
    with ZipFile(output) as archive:
        names = set(archive.namelist())
    assert names == {"manifest.json", "messages.jsonl", "runtime-evidence.json"}
    manifest = _read_json(output, "manifest.json")
    runtime_evidence = _read_json(output, "runtime-evidence.json")
    assert manifest["scope"] == DiagnosisScope.INSTANCE.value
    assert manifest["context_id"] is None
    assert manifest["run_id"] is None
    assert {"perdura_version", "python_version", "os_info"} <= manifest.keys()
    instance_evidence = runtime_evidence["instance"]
    assert instance_evidence["root"] == instance_dir.as_posix()
    # The bundle answers "what did this process inherit" without copying a
    # declared value, so a reader sees the boundary rather than the setting.
    host_environment = instance_evidence["host_environment"]
    assert set(host_environment) == {
        "declared_present",
        "undeclared_perdura_names",
        "outbound_tls_trust",
    }
    assert all(
        set(entry) == {"name", "boundary"}
        for entry in host_environment["declared_present"]
    )
    collector_diagnostics = manifest["collector_diagnostics"]
    assert isinstance(collector_diagnostics, list)
    assert [item["code"] for item in collector_diagnostics] == [
        "host_log_missing",
        "installation_evidence_missing",
        "installation_evidence_missing",
        "installation_evidence_missing",
    ]


def test_writer_refuses_a_structured_member_that_is_invalid_after_redaction(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    instance_dir.mkdir()
    output = tmp_path / "diagnosis.zip"
    bundle = DiagnosticBundle(
        generated_at=datetime.now(UTC),
        bundle_name="invalid-redaction",
        scope=DiagnosisScope.INSTANCE,
        context_id=None,
        run_id=None,
        files=(
            DiagnosticBundleFile(
                relative_path="messages.jsonl",
                logical_section=DiagnosticSection.MESSAGE_LOG,
                content_type=DiagnosticContentType.JSONL,
                producer_collector_name="test",
                content=b'{"value": "unterminated}\n',
            ),
        ),
        export_diagnostics=build_diagnostic_bundle(
            store_root=instance_dir
        ).export_diagnostics,
    )

    with pytest.raises(DiagnosticBundleError, match="invalid JSONL"):
        write_diagnostic_bundle(bundle, output)
    assert not output.exists()


def test_global_diagnosis_includes_redacted_host_process_log(
    tmp_path: Path,
    monkeypatch,
) -> None:
    instance_dir = tmp_path / "instance"
    log_dir = instance_dir / "_instance" / "logs"
    log_dir.mkdir(parents=True)
    secret = "distinct-host-log-secret"  # pragma: allowlist secret
    monkeypatch.setenv("PERDURA_DIAG_SECRET_TOKEN", secret)
    with ZipFile(log_dir / "host.2026-07-22_21-00-00.log.zip", "w") as archive:
        archive.writestr(
            "host.2026-07-22_21-00-00.log",
            "primary rotated failure\n",
        )
    (log_dir / "host.log").write_text(
        f"gateway failure token={secret}\n",
        encoding="utf-8",
    )
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(build_diagnostic_bundle(store_root=instance_dir), output)

    with ZipFile(output) as archive:
        process_log = archive.read("host.log").decode("utf-8")
    assert "gateway failure" in process_log
    assert "primary rotated failure" in process_log
    assert secret not in process_log


def test_diagnosis_masks_the_instance_api_token_without_exporting_its_file(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    instance_admin = instance_dir / "_instance"
    log_dir = instance_admin / "logs"
    log_dir.mkdir(parents=True)
    api_token = InstanceApiToken(instance_dir).ensure()
    (log_dir / "host.log").write_text(
        f"unexpected input {api_token} during request\n", encoding="utf-8"
    )
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(build_diagnostic_bundle(store_root=instance_dir), output)

    with ZipFile(output) as archive:
        assert set(archive.namelist()) == {
            "manifest.json",
            "messages.jsonl",
            "runtime-evidence.json",
            "host.log",
        }
        process_log = archive.read("host.log").decode("utf-8")
        exported_content = b"\n".join(
            archive.read(member) for member in archive.namelist()
        )
    assert process_log == (
        "===== host.log =====\n"
        "unexpected input <secret:instance-api-token> during request\n"
    )
    assert api_token.encode("utf-8") not in exported_content


def test_run_diagnosis_uses_explicit_nested_identity_and_one_manifest(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    seed_message_log(instance_dir, context_id="job-1", run_id="task-1")
    output = tmp_path / "diagnosis.zip"

    bundle = build_diagnostic_bundle(
        store_root=instance_dir,
        context_id="job-1",
        run_id="task-1",
    )
    write_diagnostic_bundle(bundle, output)

    manifest = _read_json(output, "manifest.json")
    assert manifest["scope"] == DiagnosisScope.RUN.value
    assert manifest["context_id"] == "job-1"
    assert manifest["run_id"] == "task-1"
    with ZipFile(output) as archive:
        messages = archive.read("messages.jsonl").decode("utf-8")
    assert "inference.admitted" in messages
    assert '"context_id":"job-1"' in messages


def test_context_diagnosis_exports_every_owned_run_and_no_other_context(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    seed_message_log(instance_dir, context_id="job-1", run_id="task-1")
    seed_message_log(instance_dir, context_id="job-2", run_id="task-2")
    output = tmp_path / "job.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(store_root=instance_dir, context_id="job-1"),
        output,
    )

    manifest = _read_json(output, "manifest.json")
    assert manifest["scope"] == DiagnosisScope.CONTEXT.value
    assert manifest["context_id"] == "job-1"
    assert manifest["run_id"] is None
    with ZipFile(output) as archive:
        messages = archive.read("messages.jsonl").decode("utf-8")
    assert "task-1" in messages
    assert '"context_id":"job-1"' in messages


def test_global_diagnosis_exports_every_current_context_with_unambiguous_identity(
    tmp_path: Path,
) -> None:
    instance_dir = tmp_path / "instance"
    seed_message_log(instance_dir, context_id="job-1", run_id="task-1")
    seed_message_log(instance_dir, context_id="job-2", run_id="task-2")
    output = tmp_path / "global.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(store_root=instance_dir),
        output,
    )

    manifest = _read_json(output, "manifest.json")
    assert manifest["scope"] == DiagnosisScope.INSTANCE.value
    assert manifest["context_id"] is None
    assert manifest["run_id"] is None
    with ZipFile(output) as archive:
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode("utf-8").splitlines()
        ]
    assert {message["context_id"] for message in messages} == {"job-1", "job-2"}


def test_every_archive_member_is_redacted_by_the_same_writer(
    tmp_path: Path,
    monkeypatch,
) -> None:
    secret_run_id = "secret-task-value"
    instance_dir = tmp_path / "instance"
    seed_message_log(instance_dir, context_id="job-1", run_id=secret_run_id)
    monkeypatch.setenv("PERDURA_DIAG_SECRET_TOKEN", secret_run_id)
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=instance_dir,
            context_id="job-1",
            run_id=secret_run_id,
        ),
        output,
    )

    with ZipFile(output) as archive:
        rendered = b"\n".join(archive.read(name) for name in archive.namelist())
    assert secret_run_id.encode("utf-8") not in rendered


def test_subtree_diagnosis_does_not_guess_a_missing_directory(tmp_path: Path) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="on-disk", run_id="run-1")

    with pytest.raises(DiagnosticBundleError) as captured:
        build_diagnostic_bundle(
            store_root=store_root,
            context_id="on-disk",
            include_descendants=True,
        )

    assert captured.value.code.value == "context_directory_missing"
    assert captured.value.diagnostics is not None
    assert captured.value.diagnostics.evidence_status.value == "partial"


def test_include_descendants_requires_a_context_and_refuses_a_run(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="include_descendants"):
        build_diagnostic_bundle(store_root=tmp_path, include_descendants=True)
    with pytest.raises(ValueError, match="include_descendants"):
        build_diagnostic_bundle(
            store_root=tmp_path,
            context_id="workspace",
            run_id="run-1",
            include_descendants=True,
        )


def test_the_dashboard_says_why_no_diagnosis_was_made(tmp_path: Path) -> None:
    instance_dir = tmp_path / "instance"
    seed_message_log(instance_dir, context_id="job-1", run_id="task-1")
    secrets = instance_dir / "secrets" / "secrets.json"
    secrets.parent.mkdir(parents=True)
    secrets.symlink_to(secrets)
    output = tmp_path / "diagnosis.zip"

    with pytest.raises(DiagnosisUnavailableError) as refused:
        write_inference_diagnostic_bundle(
            instance_dir, ContextId("job-1"), InferenceAddress("task-1"), output
        )

    told = boundary_error_from_exception(refused.value)
    assert isinstance(told, UnavailableBoundaryError)
    assert "could not be read" in told.problem.message
    assert not output.exists()
