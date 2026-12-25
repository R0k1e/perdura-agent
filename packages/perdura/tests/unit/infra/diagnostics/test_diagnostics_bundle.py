"""Recovered behavior: the diagnostic support bundle artifact and its redaction.

Every assertion reads persisted bundle bytes (the archive members and the
manifest) rather than collector call order.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from helpers.json_narrowing import as_dict, as_list
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.diagnostics._bundle_contracts import (
    DiagnosticBundleError,
    DiagnosticBundleErrorCode,
)
from perdura.infra.diagnostics.bundle import (
    build_diagnostic_bundle,
    build_failed_diagnostic_bundle,
    write_diagnostic_bundle,
)
from perdura.infra.diagnostics.redaction import (
    load_registered_secret_replacements,
    redact_text_value,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    namespace_generation_path,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileStore,
    resolve_runtime_diagnostic_file_path,
)
from perdura.infra.telemetry.span_file import JsonlSpanExporter, resolve_span_file_path
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
)
from unit.host.diagnostics.diagnostic_bundle_fixtures import (
    seed_canonical_context_tree,
    seed_message_log,
)

CONTEXT_ID = "context-diagnosis"
RUN_ID = "run-diagnosis"


def _write_run_bundle(store_root: Path, output: Path) -> Path:
    return write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=store_root, context_id=CONTEXT_ID, run_id=RUN_ID
        ),
        output,
    )


def _member_json(archive_path: Path, member: str) -> dict[str, object]:
    with ZipFile(archive_path) as archive:
        return json.loads(archive.read(member).decode("utf-8"))


def _member_jsonl(archive_path: Path, member: str) -> list[dict[str, object]]:
    with ZipFile(archive_path) as archive:
        raw = archive.read(member).decode("utf-8")
    return [json.loads(line) for line in raw.splitlines() if line]


def test_diagnosis_keeps_a_long_plain_token_and_redacts_url_userinfo(tmp_path):
    root = tmp_path / "instance"
    logs = root / "_instance" / "logs"
    logs.mkdir(parents=True)
    plain_token = "x" * (1024 * 1024)
    (logs / "host.log").write_text(
        plain_token
        + " https://operator:private-password@example.invalid/path\n"  # pragma: allowlist secret
    )
    output = tmp_path / "diagnosis.zip"
    write_diagnostic_bundle(build_diagnostic_bundle(store_root=root), output)
    with ZipFile(output) as archive:
        log = archive.read("host.log").decode()
    assert (
        log
        == "===== host.log =====\n"
        + plain_token
        + " https://<redacted:credential>@example.invalid/path\n"  # pragma: allowlist secret
    )


def _seed_runtime_diagnostic(
    store_root: Path,
    *,
    run_id: str | None,
    summary: str,
    context_id: str = CONTEXT_ID,
    code: RuntimeDiagnosticCode = RuntimeDiagnosticCode.INFERENCE_RETRY,
    attempt: int = 1,
    provider: str = "openai",
) -> None:
    """Persist one retry/degradation record through the real store writer."""

    diagnostic_path = resolve_runtime_diagnostic_file_path(store_root)
    diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(
        RuntimeDiagnosticFileStore(diagnostic_path, retention_max_records=500)
    ) as store:
        store.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=code,
                occurred_at=1.0,
                summary=summary,
                context_id=ContextId(context_id),
                inference_id=None if run_id is None else InferenceAddress(run_id),
                operation_id=None if run_id is None else OperationId(run_id),
                attempt=attempt,
                provider=provider,
            )
        )


def _seed_spans(
    store_root: Path,
    *,
    context_id: str,
    run_id: str,
    span_names: tuple[str, ...],
    max_bytes: int = 1_000_000,
    child_contexts: tuple[tuple[str, str, str], ...] = (),
) -> None:
    """Emit retained spans through the real OTel capture exporter.

    The root span carries the trace's ``perdura.context_id`` and
    ``perdura.run_id``. Child names without their own identity are read back
    through that root. ``child_contexts`` entries are
    ``(span name, context id, run id)`` and store those identities on the
    child span, so one trace can cross two Contexts.
    """

    (store_root / "_instance").mkdir(parents=True, exist_ok=True)
    exporter = JsonlSpanExporter(
        resolve_span_file_path(store_root), max_bytes=max_bytes
    )
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: "perdura"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("diagnostics-bundle-test")
    root_name, *child_names = span_names
    with tracer.start_as_current_span(
        root_name,
        attributes={"perdura.context_id": context_id, "perdura.run_id": run_id},
    ):
        for child_name in child_names:
            with tracer.start_as_current_span(child_name):
                pass
        for child_name, child_context_id, child_run_id in child_contexts:
            with tracer.start_as_current_span(
                child_name,
                attributes={
                    "perdura.context_id": child_context_id,
                    "perdura.run_id": child_run_id,
                },
            ):
                pass
    provider.shutdown()
    exporter.shutdown()


def test_run_diagnosis_reads_namespace_generation_from_canonical_runs_path(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    generation = namespace_generation_path(
        store_root,
        ContextId(CONTEXT_ID),
        "terminal-1",
    )
    generation.parent.mkdir(parents=True, exist_ok=True)
    payload = b"namespace-generation-canonical-bytes"
    generation.write_bytes(payload)
    output = tmp_path / "diagnosis.zip"

    _write_run_bundle(store_root, output)

    runtime_evidence = _member_json(output, "runtime-evidence.json")
    namespace = runtime_evidence["contexts"][0]["runs"][0]["namespace_generation"]
    assert namespace["exists"] is True
    assert namespace["manifest_sha256"] == [hashlib.sha256(payload).hexdigest()]
    assert namespace["generation_count"] == 1
    assert namespace["path"] == generation.parent.parent.as_posix()


def test_run_diagnosis_manifest_identifies_the_run_and_every_section_state(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    output = tmp_path / "diagnosis.zip"

    _write_run_bundle(store_root, output)

    manifest = _member_json(output, "manifest.json")
    assert manifest["context_id"] == CONTEXT_ID
    assert manifest["run_id"] == RUN_ID
    assert manifest["scope"] == "run"

    entries = manifest["files"]
    assert isinstance(entries, list)
    with ZipFile(output) as archive:
        archived = set(archive.namelist())
    recorded = {str(entry["relative_path"]) for entry in entries}
    assert recorded == archived - {"manifest.json"}

    for entry in entries:
        assert entry["byte_size"] > 0
        assert len(str(entry["sha256"])) == 64
        assert str(entry["producer_collector_name"]) != ""

    unavailable = manifest["collector_diagnostics"]
    assert isinstance(unavailable, list)
    # The seeded store has no namespace generation or sandbox evidence, so
    # every unavailable section is named rather than silently dropped.
    assert {str(item["code"]) for item in unavailable} >= {
        "namespace_generation_missing",
        "sandbox_boot_not_started",
    }
    for item in unavailable:
        assert str(item["message"]) != ""


def test_degraded_diagnosis_inputs_yield_contextual_evidence_not_an_opaque_crash(
    tmp_path: Path,
) -> None:
    absent_store = tmp_path / "absent-instance"
    empty_store = tmp_path / "empty-instance"
    empty_store.mkdir()
    wrong_run_store = tmp_path / "wrong-task-instance"
    seed_message_log(
        wrong_run_store, context_id=CONTEXT_ID, run_ids=("some-other-run",)
    )

    failing_inputs = (
        (absent_store, DiagnosticBundleErrorCode.STORE_ROOT_MISSING, "store_root"),
        (empty_store, DiagnosticBundleErrorCode.CONTEXT_ROOT_MISSING, "context_root"),
        (
            wrong_run_store,
            DiagnosticBundleErrorCode.RUN_MISSING_IN_CONTEXT,
            "run_id",
        ),
    )
    for index, (store_root, expected_code, context_key) in enumerate(failing_inputs):
        with pytest.raises(DiagnosticBundleError) as failure:
            build_diagnostic_bundle(
                store_root=store_root, context_id=CONTEXT_ID, run_id=RUN_ID
            )
        assert failure.value.code is expected_code
        assert context_key in failure.value.context
        assert failure.value.reason != ""
        diagnostics = failure.value.diagnostics
        assert diagnostics is not None
        partial = tmp_path / f"partial-{index}.zip"
        write_diagnostic_bundle(build_failed_diagnostic_bundle(diagnostics), partial)
        exported = _member_json(partial, "manifest.json")
        assert exported["error_code"] == expected_code.value
        assert exported["context_id"] == CONTEXT_ID
        assert exported["run_id"] == RUN_ID
        assert exported["evidence_status"] == "complete"

    absent_workdir_store = tmp_path / "absent-workdir-instance"
    seed_message_log(absent_workdir_store, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    absent_workdir_output = tmp_path / "absent-workdir.zip"
    _write_run_bundle(absent_workdir_store, absent_workdir_output)
    absent_manifest = _member_json(absent_workdir_output, "manifest.json")
    absent_codes = {
        str(item["code"])
        for item in as_list(
            absent_manifest["collector_diagnostics"],
            description="collector_diagnostics",
        )
    }
    assert "sandbox_boot_not_started" in absent_codes

    non_git_store = tmp_path / "non-git-instance"
    seed_message_log(non_git_store, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    non_git_workdir = context_workspace_root(non_git_store, ContextId(CONTEXT_ID))
    non_git_workdir.mkdir(parents=True)
    (non_git_workdir / "notes.txt").write_text("evidence", encoding="utf-8")
    non_git_output = tmp_path / "non-git.zip"
    _write_run_bundle(non_git_store, non_git_output)
    non_git_manifest = _member_json(non_git_output, "manifest.json")
    assert non_git_manifest["collector_diagnostics"] != []
    assert str(non_git_manifest["python_version"]) != ""


def test_missing_run_diagnosis_offers_bounded_recent_candidates(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    present = tuple(f"run-{index:02d}" for index in range(8))
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=present)

    with pytest.raises(DiagnosticBundleError) as failure:
        build_diagnostic_bundle(
            store_root=store_root, context_id=CONTEXT_ID, run_id="run-absent"
        )

    diagnostics = failure.value.diagnostics
    assert diagnostics is not None
    candidates = diagnostics.run_candidates
    assert len(candidates) == 5
    assert set(candidates) < set(present)
    assert candidates == present[-5:]


def test_registered_secret_is_redacted_from_every_persisted_bundle_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "diagnosis-secret-token-value"  # pragma: allowlist secret
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(secret,))
    monkeypatch.setenv("PERDURA_RECOVERED_DIAG_TOKEN", secret)
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=store_root, context_id=CONTEXT_ID, run_id=secret
        ),
        output,
    )

    with ZipFile(output) as archive:
        members = archive.namelist()
        persisted = b"\n".join(archive.read(name) for name in members)
    assert len(members) > 1
    assert secret.encode("utf-8") not in persisted
    assert b"<secret:PERDURA_RECOVERED_DIAG_TOKEN>" in persisted


def test_short_environment_value_is_not_registered_as_a_redactable_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_RECOVERED_CHILD_SESSION_TOKEN", "1")
    monkeypatch.setenv("PERDURA_RECOVERED_LONG_API_TOKEN", "long-enough-secret")

    replacements = load_registered_secret_replacements(tmp_path)

    registered = {plaintext for plaintext, _ in replacements}
    assert "long-enough-secret" in registered
    payload = '{"attempt": 1, "credentialless": "long-enough-secret"}'
    redacted = redact_text_value(payload, replacements)
    assert '"attempt": 1' in redacted
    _value_to_redact_1 = "long-enough-secret"
    assert _value_to_redact_1 not in redacted


def test_manifest_reports_redaction_without_disclosing_the_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "diagnosis-secret-token-value"  # pragma: allowlist secret
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(secret,))
    monkeypatch.setenv("PERDURA_RECOVERED_DIAG_TOKEN", secret)
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=store_root, context_id=CONTEXT_ID, run_id=secret
        ),
        output,
    )

    with ZipFile(output) as archive:
        manifest_bytes = archive.read("manifest.json")
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    assert {str(entry["redaction_status"]) for entry in manifest["files"]} == {
        "redacted"
    }
    assert secret.encode("utf-8") not in manifest_bytes
    assert manifest["run_id"] == "<secret:PERDURA_RECOVERED_DIAG_TOKEN>"


def test_run_diagnosis_scopes_retry_and_span_evidence_to_the_selected_run(
    tmp_path: Path,
) -> None:
    """One penetrating case: a sibling Run's evidence never leaks in.

    ``run-diagnosis`` has one retained diagnostic and two retained spans;
    its sibling ``run-diagnosis-sibling`` (same Context, not selected) has three
    diagnostics and five spans of its own. Diagnosing ``run-diagnosis``
    alone must read only its own evidence, matching how ``messages.jsonl``
    already scopes to the selected Run.
    """

    store_root = tmp_path / "instance"
    sibling_run_id = "run-diagnosis-sibling"
    seed_message_log(
        store_root, context_id=CONTEXT_ID, run_ids=(RUN_ID, sibling_run_id)
    )
    _seed_runtime_diagnostic(store_root, run_id=RUN_ID, summary="selected retry")
    _seed_spans(
        store_root,
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        span_names=("inference.generate", "inference.generate.attempt"),
    )
    for index in range(3):
        _seed_runtime_diagnostic(
            store_root,
            run_id=sibling_run_id,
            summary=f"sibling retry {index}",
        )
    _seed_spans(
        store_root,
        context_id=CONTEXT_ID,
        run_id=sibling_run_id,
        span_names=(
            "sibling.root",
            "sibling.child-1",
            "sibling.child-2",
            "sibling.child-3",
            "sibling.child-4",
        ),
    )
    other_context_id = "another-context"
    seed_message_log(store_root, context_id=other_context_id, run_id=RUN_ID)
    _seed_runtime_diagnostic(
        store_root,
        context_id=other_context_id,
        run_id=RUN_ID,
        summary="another Context with the same Run identity",
    )
    _seed_spans(
        store_root,
        context_id=other_context_id,
        run_id=RUN_ID,
        span_names=("another-context.root",),
    )
    output = tmp_path / "diagnosis.zip"

    _write_run_bundle(store_root, output)

    diagnostics = _member_jsonl(output, "diagnostics.jsonl")
    assert len(diagnostics) == 1
    assert diagnostics[0]["inference_id"] == RUN_ID
    assert diagnostics[0]["summary"] == "selected retry"

    spans = _member_jsonl(output, "spans.jsonl")
    assert len(spans) == 2
    assert {span["name"] for span in spans} == {
        "inference.generate",
        "inference.generate.attempt",
    }
    assert any(span["inference_id"] == RUN_ID for span in spans)

    manifest = _member_json(output, "manifest.json")
    recorded = {
        str(entry["relative_path"])
        for entry in as_list(manifest["files"], description="files")
    }
    assert {"diagnostics.jsonl", "spans.jsonl"} <= recorded
    with ZipFile(output) as archive:
        archived = set(archive.namelist())
    assert recorded == archived - {"manifest.json"}


def test_run_diagnosis_reports_span_file_rotation_in_manifest(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    for index in range(3):
        _seed_spans(
            store_root,
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            span_names=(f"step-{index}",),
            max_bytes=1,
        )
    output = tmp_path / "diagnosis.zip"

    _write_run_bundle(store_root, output)

    spans = _member_jsonl(output, "spans.jsonl")
    assert {span["name"] for span in spans} == {"step-1", "step-2"}
    manifest = _member_json(output, "manifest.json")
    span_entry = next(
        entry
        for entry in as_list(manifest["files"], description="files")
        if entry["relative_path"] == "spans.jsonl"
    )
    assert span_entry["truncation_status"] == "truncated"
    codes = {
        str(item["code"])
        for item in as_list(
            manifest["collector_diagnostics"],
            description="collector_diagnostics",
        )
    }
    assert "spans_retention_pruned" in codes


def test_registered_secret_in_diagnostic_summary_is_redacted_from_diagnostics_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "diagnosis-retry-secret-value"  # pragma: allowlist secret
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id=CONTEXT_ID, run_ids=(RUN_ID,))
    monkeypatch.setenv("PERDURA_RECOVERED_RETRY_TOKEN", secret)
    _seed_runtime_diagnostic(
        store_root,
        run_id=RUN_ID,
        summary=f"provider rejected token {secret}",
    )
    output = tmp_path / "diagnosis.zip"

    _write_run_bundle(store_root, output)

    with ZipFile(output) as archive:
        persisted = archive.read("diagnostics.jsonl")
    assert secret.encode("utf-8") not in persisted
    assert b"<secret:PERDURA_RECOVERED_RETRY_TOKEN>" in persisted


def test_diagnosis_replaces_the_home_directory_and_login_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = "perdura-tester"
    home = tmp_path / "Users" / login
    store_root = home / ".perdura"
    logs = store_root / "_instance" / "logs"
    logs.mkdir(parents=True)
    (logs / "host.log").write_text(
        f"opened path={store_root}/_instance/db/domain.db\n"
        f"owner={login} profile=/home/{login}/.zshrc\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOGNAME", login)
    monkeypatch.setenv("USER", login)
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(build_diagnostic_bundle(store_root=store_root), output)

    with ZipFile(output) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    persisted = b"\n".join(members.values())
    assert str(home).encode() not in persisted
    assert login.encode() not in persisted
    assert b"~/.perdura/_instance/db/domain.db" in members["host.log"]
    for name, content in members.items():
        if name.endswith(".json"):
            json.loads(content)


def test_subtree_diagnosis_scopes_trace_evidence_to_selected_contexts(
    tmp_path: Path,
) -> None:
    """Selected Context evidence survives a missing store and a missing run id.

    The missing and corrupt children have retained diagnostics and spans but no
    readable MessageLog. The root has a Context-level diagnostic with no run.
    One trace rooted in the failed child also carries a grandchild span and a
    sibling span. A second trace is rooted in the sibling, outside the
    subtree: its child span names the failed child, and another span on that
    trace names Personal. The archive keeps the selected child span and its
    recorded Context and Run, and keeps neither outside span.
    """

    store_root = tmp_path / "instance"
    tree = seed_canonical_context_tree(store_root)
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.root,
        run_id=None,
        summary="context-level retry",
    )
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.failed_child,
        run_id=tree.failed_run_id,
        summary="failed child retry",
    )
    _seed_spans(
        store_root,
        context_id=tree.failed_child,
        run_id=tree.failed_run_id,
        span_names=("failed-child.root",),
    )
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.grandchild,
        run_id=tree.grandchild_run_id,
        summary="grandchild retry",
    )
    _seed_spans(
        store_root,
        context_id=tree.grandchild,
        run_id=tree.grandchild_run_id,
        span_names=("grandchild.root",),
    )
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.missing_child,
        run_id="missing-run",
        summary="missing child retry",
    )
    _seed_spans(
        store_root,
        context_id=tree.missing_child,
        run_id="missing-run",
        span_names=("missing-child.root",),
    )
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.corrupt_child,
        run_id="corrupt-run",
        summary="corrupt child retry",
    )
    _seed_spans(
        store_root,
        context_id=tree.corrupt_child,
        run_id="corrupt-run",
        span_names=("corrupt-child.root",),
    )
    _seed_spans(
        store_root,
        context_id=tree.failed_child,
        run_id=tree.failed_run_id,
        span_names=("shared.selected",),
        child_contexts=(
            ("shared.grandchild", tree.grandchild, tree.grandchild_run_id),
            ("shared.sibling", tree.sibling, tree.sibling_run_id),
        ),
    )
    _seed_runtime_diagnostic(
        store_root,
        context_id=tree.sibling,
        run_id=tree.sibling_run_id,
        summary="sibling retry",
    )
    _seed_spans(
        store_root,
        context_id=tree.sibling,
        run_id=tree.sibling_run_id,
        span_names=("sibling.root",),
        child_contexts=(
            ("buried.under-sibling", tree.failed_child, tree.failed_run_id),
            ("buried.outside-sibling", tree.personal, "personal-run"),
        ),
    )
    output = tmp_path / "diagnosis.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=store_root,
            context_id=tree.root,
            include_descendants=True,
        ),
        output,
    )

    diagnostics = _member_jsonl(output, "diagnostics.jsonl")
    assert {item["summary"] for item in diagnostics} == {
        "context-level retry",
        "failed child retry",
        "grandchild retry",
        "missing child retry",
        "corrupt child retry",
    }
    assert {item["context_id"] for item in diagnostics} == {
        tree.root,
        tree.failed_child,
        tree.grandchild,
        tree.missing_child,
        tree.corrupt_child,
    }
    context_level = [
        item for item in diagnostics if item["summary"] == "context-level retry"
    ]
    assert [item["inference_id"] for item in context_level] == [None]
    assert [item["context_id"] for item in context_level] == [tree.root]
    spans = _member_jsonl(output, "spans.jsonl")
    assert {span["name"] for span in spans} == {
        "failed-child.root",
        "grandchild.root",
        "missing-child.root",
        "corrupt-child.root",
        "shared.selected",
        "shared.grandchild",
        "buried.under-sibling",
    }
    assert {span["inference_id"] for span in spans} == {
        tree.failed_run_id,
        tree.grandchild_run_id,
        "missing-run",
        "corrupt-run",
    }
    assert len({span["span_id"] for span in spans}) == len(spans)
    by_name = {str(span["name"]): span for span in spans}
    assert by_name["shared.selected"]["context_id"] == tree.failed_child
    assert by_name["shared.grandchild"]["context_id"] == tree.grandchild
    assert by_name["missing-child.root"]["context_id"] == tree.missing_child
    assert by_name["corrupt-child.root"]["context_id"] == tree.corrupt_child
    buried = by_name["buried.under-sibling"]
    assert buried["context_id"] == tree.failed_child
    assert buried["inference_id"] == tree.failed_run_id
    assert buried["parent_span_id"] is not None
    assert all(span["span_id"] != buried["parent_span_id"] for span in spans)
    manifest = _member_json(output, "manifest.json")
    assert manifest["evidence_status"] == "partial"
    assert manifest["scope"] == "subtree"
    selection = as_dict(manifest["selection"], description="selection")
    members = [
        as_dict(member, description="selection member")
        for member in as_list(selection["members"], description="selection members")
    ]
    assert [member["context_id"] for member in members] == [
        tree.root,
        tree.failed_child,
        tree.grandchild,
        tree.closed_child,
        tree.missing_child,
        tree.corrupt_child,
    ]
    by_id = {member["context_id"]: member for member in members}
    assert by_id[tree.grandchild]["parent_context_id"] == tree.failed_child
    assert by_id[tree.grandchild]["store_readable"] is True
    assert by_id[tree.missing_child]["store_readable"] is False
    assert by_id[tree.missing_child]["parent_context_id"] == tree.root
    assert by_id[tree.corrupt_child]["store_readable"] is False
    assert by_id[tree.corrupt_child]["parent_context_id"] == tree.root
    assert tree.sibling not in by_id
    codes = {
        str(item["code"])
        for item in as_list(
            manifest["collector_diagnostics"],
            description="collector_diagnostics",
        )
        if isinstance(item, dict)
    }
    assert {
        "descendant_context_root_missing",
        "descendant_message_log_unreadable",
        "incomplete_evidence",
    } <= codes
