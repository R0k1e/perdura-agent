"""Task-scoped collector behavior within the unified diagnosis archive."""

from __future__ import annotations

import gc
import hashlib
import json
import warnings
from pathlib import Path
from zipfile import ZipFile

import pytest
from diagnostic_bundle_fixtures import (
    seed_canonical_context_tree,
    seed_message_log,
)
from perdura.infra.diagnostics.bundle import (
    DiagnosticBundleError,
    build_diagnostic_bundle,
    build_failed_diagnostic_bundle,
    write_diagnostic_bundle,
)
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    namespace_generation_dir,
)
from perdura.primitive.identities import ContextId

_EXPECTED_FILES = {
    "manifest.json",
    "messages.jsonl",
    "runtime-evidence.json",
}


def _read_json(path: Path, member: str) -> dict[str, object]:
    with ZipFile(path) as archive:
        return json.loads(archive.read(member).decode("utf-8"))


def test_run_diagnosis_uses_only_canonical_durable_inputs(tmp_path: Path) -> None:
    store_root = tmp_path / "instance"
    message_log = seed_message_log(
        store_root,
        context_id="job-1",
        run_id="task-1",
        include_resource=True,
    )
    locator = (
        store_root
        / "contexts"
        / hashlib.sha256(b"job-1").hexdigest()
        / "resources"
        / "sha256/ba/ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    locator.parent.mkdir(parents=True, exist_ok=True)
    locator.write_bytes(b"abc")
    generation = (
        namespace_generation_dir(
            store_root,
            ContextId("job-1"),
            "terminal-1",
        )
        / "manifest.json"
    )
    generation.parent.mkdir(parents=True)
    generation.write_bytes(b'{"schema_version":1}')
    before = (message_log.read_bytes(), message_log.stat().st_mtime_ns)
    output = tmp_path / "diagnosis.zip"

    bundle = build_diagnostic_bundle(
        store_root=store_root,
        context_id="job-1",
        run_id="task-1",
    )
    write_diagnostic_bundle(bundle, output)

    with ZipFile(output) as archive:
        assert set(archive.namelist()) == _EXPECTED_FILES
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode("utf-8").splitlines()
        ]
    assert [message["message"]["message_name"] for message in messages] == [
        "run.admitted",
        "run.started",
        "run.opening_brief",
    ]
    assert {message["context_id"] for message in messages} == {"job-1"}
    runtime_evidence = _read_json(output, "runtime-evidence.json")
    resource_index = runtime_evidence["contexts"][0]["resources"]
    assert resource_index[0]["content_valid"] is True
    generation_metadata = runtime_evidence["contexts"][0]["runs"][0][
        "namespace_generation"
    ]
    assert generation_metadata["deserialized"] is False
    assert generation_metadata["generation_count"] == 1
    assert generation_metadata["manifest_sha256"] == [
        hashlib.sha256(b'{"schema_version":1}').hexdigest()
    ]
    assert (message_log.read_bytes(), message_log.stat().st_mtime_ns) == before


def test_failed_run_collection_uses_the_same_partial_archive_manifest(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="job-1", run_id="recent-task")
    output = tmp_path / "partial.zip"

    with pytest.raises(DiagnosticBundleError) as exc_info:
        build_diagnostic_bundle(
            store_root=store_root,
            context_id="job-1",
            run_id="missing-task",
        )
    diagnostics = exc_info.value.diagnostics
    if diagnostics is None:
        raise AssertionError("diagnosis failure did not provide partial diagnostics")
    write_diagnostic_bundle(build_failed_diagnostic_bundle(diagnostics), output)

    manifest = _read_json(output, "manifest.json")
    collector_diagnostics = manifest["collector_diagnostics"]
    assert isinstance(collector_diagnostics, list)
    diagnostic_codes = {item["code"] for item in collector_diagnostics}
    assert "run_missing_in_context" in diagnostic_codes
    assert manifest["run_candidates"] == ["recent-task"]
    with ZipFile(output) as archive:
        assert set(archive.namelist()) == {"manifest.json"}


def test_run_diagnosis_closes_every_store_connection_it_opens(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="job-1", run_id="task-1")
    # Finalize connections earlier tests left behind, so only the ones this
    # diagnosis opens can warn below.
    gc.collect()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        build_diagnostic_bundle(
            store_root=store_root,
            context_id="job-1",
            run_id="task-1",
        )
        gc.collect()

    unclosed = [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, ResourceWarning)
    ]
    assert unclosed == []


def test_subtree_builder_exports_descendants_and_excludes_the_sibling(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    tree = seed_canonical_context_tree(store_root)
    output = tmp_path / "subtree.zip"

    write_diagnostic_bundle(
        build_diagnostic_bundle(
            store_root=store_root,
            context_id=tree.root,
            include_descendants=True,
        ),
        output,
    )

    manifest = _read_json(output, "manifest.json")
    assert manifest["scope"] == "subtree"
    assert manifest["context_id"] == tree.root
    assert manifest["run_id"] is None
    assert manifest["evidence_status"] == "partial"
    members = manifest["selection"]["members"]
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
    with ZipFile(output) as archive:
        messages = [
            json.loads(line)
            for line in archive.read("messages.jsonl").decode().splitlines()
        ]
    assert {message["context_id"] for message in messages} == {
        tree.root,
        tree.failed_child,
        tree.grandchild,
        tree.closed_child,
    }
    encoded = "\n".join(json.dumps(message) for message in messages)
    assert "context.closed" in encoded
    assert tree.operation_id in encoded
    assert tree.grandchild_run_id in encoded
    assert tree.sibling not in encoded
