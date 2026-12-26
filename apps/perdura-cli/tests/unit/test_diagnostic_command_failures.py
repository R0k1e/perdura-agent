"""Failure behavior for unreadable MessageLog support export."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from perdura import __main__ as cli_entrypoint
from perdura.cli.composition.diagnostic import run_diagnose
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.primitive.identities import ContextId
from unit.host.diagnostics.diagnostic_bundle_fixtures import seed_message_log


def _stderr_payload(captured: str) -> dict[str, object]:
    payloads = [
        json.loads(line)
        for line in captured.splitlines()
        if line.startswith("{") and line.endswith("}")
    ]
    assert len(payloads) == 1
    return payloads[0]


def test_unreadable_message_log_writes_observation_only_partial_bundle(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    store_root = tmp_path / "instance"
    message_log = context_store_path(store_root, ContextId("job-1"))
    message_log.parent.mkdir(parents=True)
    message_log.write_text("not sqlite", encoding="utf-8")
    host_log = store_root / "_instance" / "logs" / "host.log"
    host_log.parent.mkdir(parents=True)
    host_log.write_text("primary host traceback\n", encoding="utf-8")
    (store_root / "health_report.json").write_text(
        json.dumps({"failure": "installation probe failed"})
    )
    output = tmp_path / "partial.zip"
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(store_root))

    assert (
        run_diagnose(
            paths=build_instance_paths(repo_root=tmp_path, instance_dir=store_root),
            context_id="job-1",
            output=output,
        )
        == 1
    )

    printed = json.loads(capsys.readouterr().err)
    assert printed["error_code"] == "message_log_unreadable"
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json").decode())
        process_log = archive.read("host.log").decode()
        health = json.loads(archive.read("health_report.json"))
        assert set(archive.namelist()) == {
            "manifest.json",
            "host.log",
            "health_report.json",
        }
    assert manifest["error_code"] == "message_log_unreadable"
    assert manifest["scope"] == "context"
    assert manifest["evidence_status"] == "complete"
    assert manifest["error_context"]["message_log"] == message_log.as_posix()
    assert "primary host traceback" in process_log
    assert health == {"failure": "installation probe failed"}


def test_subtree_flag_requires_a_context(tmp_path: Path, capsys) -> None:
    output = tmp_path / "subtree.zip"

    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(tmp_path / "instance"),
                "export",
                "diagnose",
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 1
    )

    error = json.loads(capsys.readouterr().err)
    assert error["error_code"] == "subtree_requires_context"
    assert not output.exists()


def test_subtree_does_not_guess_a_store_without_the_directory(
    tmp_path: Path, capsys
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="on-disk", run_id="run-1")
    output = tmp_path / "missing-directory.zip"

    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(store_root),
                "export",
                "diagnose",
                "--context-id",
                "on-disk",
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 1
    )

    error = _stderr_payload(capsys.readouterr().err)
    assert error["error_code"] == "context_directory_missing"
    with ZipFile(output) as archive:
        assert "messages.jsonl" not in archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["scope"] == "subtree"
    assert manifest["context_id"] == "on-disk"
    assert manifest["selection"] is None
    assert manifest["evidence_status"] == "partial"


def test_unreadable_subtree_directory_is_partial(tmp_path: Path, capsys) -> None:
    store_root = tmp_path / "instance"
    message_log = instance_message_log_path(store_root)
    message_log.parent.mkdir(parents=True)
    message_log.write_bytes(b"not-a-sqlite-database")
    output = tmp_path / "unreadable-directory.zip"

    assert (
        cli_entrypoint.main(
            [
                "--instance",
                str(store_root),
                "export",
                "diagnose",
                "--context-id",
                "workspace",
                "--include-descendants",
                "--output",
                str(output),
            ]
        )
        == 1
    )

    error = _stderr_payload(capsys.readouterr().err)
    assert error["error_code"] == "context_directory_unreadable"
    with ZipFile(output) as archive:
        assert "messages.jsonl" not in archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["scope"] == "subtree"
    assert manifest["context_id"] == "workspace"
    assert manifest["error_code"] == "context_directory_unreadable"
    assert manifest["evidence_status"] == "partial"


def test_global_diagnose_names_a_damaged_context_and_exports_the_rest(
    tmp_path: Path, capsys
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="healthy-job", run_id="run-healthy")
    seed_message_log(store_root, context_id="damaged-job", run_id="run-damaged")
    damaged_db = context_store_path(store_root, ContextId("damaged-job"))
    with closing(sqlite3.connect(damaged_db)) as database:
        database.execute(
            "UPDATE object SET body = ? WHERE kind = 'context'",
            (b"corrupted-not-valid",),
        )
        database.commit()
    output = tmp_path / "global-with-damaged.zip"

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
        manifest = json.loads(archive.read("manifest.json"))
        evidence = json.loads(archive.read("runtime-evidence.json"))
    assert manifest["scope"] == "instance"
    assert manifest["evidence_status"] == "partial"
    assert [ctx["context_id"] for ctx in evidence["contexts"]] == ["healthy-job"]
    unreadable = [
        item
        for item in manifest["collector_diagnostics"]
        if item["code"] == "message_log_unreadable"
    ]
    assert len(unreadable) == 1
    assert "damaged-job" in unreadable[0]["message"]


def test_global_diagnose_says_that_the_directory_of_contexts_does_not_read(
    tmp_path: Path, capsys
) -> None:
    store_root = tmp_path / "instance"
    seed_message_log(store_root, context_id="ledger", run_id="run-ledger")
    directory = instance_message_log_path(store_root)
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_bytes(b"not-a-sqlite-database")
    output = tmp_path / "unreadable-directory.zip"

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
        manifest = json.loads(archive.read("manifest.json"))
        evidence = json.loads(archive.read("runtime-evidence.json"))
    assert [ctx["context_id"] for ctx in evidence["contexts"]] == ["ledger"]
    assert manifest["evidence_status"] == "partial"
    (said,) = [
        item["message"]
        for item in manifest["collector_diagnostics"]
        if item["code"] == "context_directory_unreadable"
    ]
    assert "file is not a database" in said
    assert "named by its folder" in said
