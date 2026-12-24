"""An upgrade never locks the Instance, through real Host starts on one store."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.sqlite_transaction import sqlite_transaction
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.primitive.json import canonical_json

pytestmark = pytest.mark.contract_family("runtime.plugins")

_NAME = "tally-board"
_VERSION = "0.1.0"


def _write_source(root: Path) -> Path:
    (root / "dashboard").mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": _NAME,
                "version": _VERSION,
                "description": "A small tally board an Agent built.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "ui": {"icon": "chart", "path": "dashboard/index.html"},
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (root / "dashboard" / "index.html").write_text(
        "<!doctype html><title>Tally board</title>", encoding="utf-8"
    )
    return root


def _with_removed_field(manifest: dict) -> dict:
    """The manifest as an earlier build stored it, with its ui placement."""

    (extension,) = (
        value for value in manifest["extensions"].values() if value and "ui" in value
    )
    extension["ui"]["mount_point"] = "whole_page"
    return manifest


def _store_as_an_earlier_build_did(instance: Path) -> None:
    """Rewrite the stored package record and admission the way old builds wrote them.

    Earlier builds admitted manifests whose ui declared `mount_point`; the
    current manifest model rejects that field.
    """

    with sqlite_transaction(instance_message_log_path(instance)) as connection:
        ((key, payload_json),) = (
            (key, payload)
            for key, payload in connection.execute(
                "SELECT record_key, payload_json FROM actor_state_record "
                "WHERE partition = 'instance.plugin'"
            )
            if key.startswith("package\0")
        )
        record = json.loads(unpack_record_payload(payload_json))
        record["manifest"] = _with_removed_field(record["manifest"])
        rewritten = canonical_json(record)
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = 'instance.plugin' AND record_key = ?",
            (rewritten, sha256(rewritten.encode("utf-8")).hexdigest(), key),
        )
        ((seq, data_json),) = connection.execute(
            "SELECT seq, data_json FROM message_log "
            "WHERE name = 'instance.plugin_admitted'"
        ).fetchall()
        admitted = json.loads(decode_payload_bytes(data_json))
        admitted["manifest"] = _with_removed_field(admitted["manifest"])
        connection.execute(
            "UPDATE message_log SET data_json = ? WHERE seq = ?",
            (encode_payload_bytes(canonical_json(admitted)), seq),
        )


def _upload(client: TestClient, content: bytes, key: str):
    return client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", content, "application/zip")},
        headers={"Idempotency-Key": key},
    )


def _catalog_versions(client: TestClient) -> dict[tuple[str, str], dict]:
    catalog = client.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    return {
        (family["name"], version["version"]): version
        for family in catalog.json()["packages"]
        for version in family["versions"]
    }


def _bound_plugins(client: TestClient, workspace: str) -> tuple[int, set[str]]:
    plugins = client.get(f"/ui-api/v1/contexts/{workspace}/plugins")
    assert plugins.status_code == 200, plugins.text
    body = plugins.json()
    return body["revision"], {
        item["name"] for item in body["bindings"] if item["local_binding"] is not None
    }


def test_a_stored_package_the_build_rejects_is_refused_and_removable(
    tmp_path: Path,
) -> None:
    content = build_canonical_plugin_package(_write_source(tmp_path / "app")).content
    instance = tmp_path / "instance"

    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        assert _upload(client, content, "admit-tally").status_code == 200
        created = client.post(
            "/ui-api/v1/contexts",
            json={"name": "Tally app"},
            headers={"Idempotency-Key": "create-tally"},
        )
        assert created.status_code == 200, created.text
        workspace = created.json()["context_id"]
        revision, _bound = _bound_plugins(client, workspace)
        bound = client.patch(
            f"/ui-api/v1/contexts/{workspace}/plugins/{_NAME}/binding",
            json={
                "expected_revision": revision,
                "decision": "bind",
                "version": _VERSION,
            },
            headers={"Idempotency-Key": "bind-tally"},
        )
        assert bound.status_code == 200, bound.text
        assert _NAME in _bound_plugins(client, workspace)[1]

    _store_as_an_earlier_build_did(instance)

    with open_test_http_sync_client(create_test_http_app(instance)) as client:
        for path in (
            "/ui-api/v1/personal-context",
            "/ui-api/v1/workspaces",
            f"/ui-api/v1/contexts/{workspace}",
            f"/ui-api/v1/contexts/{workspace}/progress",
            f"/ui-api/v1/contexts/{workspace}/applications",
        ):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text)
        refused = _catalog_versions(client)[(_NAME, _VERSION)]
        assert refused["refusal"] is not None
        assert "mount_point" in refused["refusal"]
        assert refused["surfaces"] == []
        assert refused["removable"] is True
        assert _NAME not in _bound_plugins(client, workspace)[1]
        applications = client.get(f"/ui-api/v1/contexts/{workspace}/applications")
        assert applications.json()["items"] == []

        removed = client.delete(
            f"/ui-api/v1/plugins/{_NAME}/{_VERSION}",
            headers={"Idempotency-Key": "remove-refused-tally"},
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["refusal"] is None
        assert (_NAME, _VERSION) not in _catalog_versions(client)

        assert _upload(client, content, "admit-tally-again").status_code == 200
        assert _catalog_versions(client)[(_NAME, _VERSION)]["refusal"] is None

    # The release was one recorded fact in the workspace's own history.
    path = context_store_path(instance, ContextId(workspace))
    with sqlite_transaction(path) as connection:
        facts = [
            json.loads(decode_payload_bytes(data_json))
            for (data_json,) in connection.execute(
                "SELECT data_json FROM message_log "
                "WHERE name = 'context.builtin_plugins_upgraded'"
            )
        ]
    assert [
        [(item["name"], item["version"]) for item in fact["releases"]] for fact in facts
    ] == [[(_NAME, _VERSION)]]


def _first_settled(state: ContextState) -> bool:
    admissions = state.code_runs.admissions
    if not admissions or admissions[0].lifecycle is None:
        return False
    return admissions[0].lifecycle.phase is not InferencePhase.QUEUED


@pytest.mark.anyio
async def test_an_inference_whose_package_the_build_refuses_ends_with_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = build_canonical_plugin_package(_write_source(tmp_path / "app")).content
    instance = tmp_path / "instance"
    # The first Host may send its request before it stops, and never reads the
    # answer.
    async with scripted_inference(instance, monkeypatch, ("Never read.",)) as inference:
        inference.hold_first_response()
        async with open_lane_host(instance) as host:
            personal = await permitted_personal_context(host)
            admitted = await host.http.post(
                "/ui-api/v1/plugins/package",
                files={"file": ("package.zip", content, "application/zip")},
                headers={"Idempotency-Key": "admit-tally"},
            )
            assert admitted.status_code == 200, admitted.text
            plugins = await host.http.get(f"/ui-api/v1/contexts/{personal}/plugins")
            bound = await host.http.patch(
                f"/ui-api/v1/contexts/{personal}/plugins/{_NAME}/binding",
                json={
                    "expected_revision": plugins.json()["revision"],
                    "decision": "bind",
                    "version": _VERSION,
                },
                headers={"Idempotency-Key": "bind-tally"},
            )
            assert bound.status_code == 200, bound.text
            await post_directed_message(host, personal, "Hello")
            stopped = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda state: bool(state.code_runs.admissions),
                what="the inference to be admitted",
            )
            assert not _first_settled(stopped)
        inference.release_first_response()
        _store_as_an_earlier_build_did(instance)
        sent = inference.request_count

        async with open_lane_host(instance) as host:
            opened = await host.http.get("/ui-api/v1/personal-context")
            assert opened.status_code == 200, opened.text
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal,
                predicate=_first_settled,
                what="the inference to end",
            )
    assert inference.request_count == sent
    lifecycle = state.code_runs.admissions[0].lifecycle
    assert lifecycle is not None
    assert lifecycle.phase is InferencePhase.FAILED
    assert lifecycle.failure is not None
    assert _NAME in lifecycle.failure.developer.summary
