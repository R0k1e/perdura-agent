"""A Builtin source change never locks a Context, and an owner failure is loud."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtins_with_edited_source
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.sqlite_transaction import sqlite_transaction
from loguru import logger
from perdura.abi.notice.message_definition import MessageScope
from perdura.bootstrap import application_host
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_on,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.primitive.json import canonical_json

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_EDITED = frozenset({"claude-code-provider", "litellm", "weixin"})


def _stored_context(store: Path, context_id: str) -> ContextState:
    path = context_store_path(store, ContextId(context_id))
    with sqlite_transaction(path) as connection:
        return assemble_context_state(
            read_current_state_on(connection, path=path, scope=MessageScope.CONTEXT)
        )


def _children(host: LaneHost, parent_id: str) -> list[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return [
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    ]


def _pins(state: ContextState) -> dict[str, str]:
    return {
        str(binding.name): str(binding.content_digest)
        for binding in state.record.declarations.plugin_bindings
    }


async def _personal_with_open_workspace(host: LaneHost, inference) -> tuple[str, str]:
    """Personal opens a continuing workspace, which waits for its next request."""

    personal_id = await permitted_personal_context(host)
    inference.enqueue_response(
        code_tool_turn(
            "Give the project its own workspace.",
            'await workspace.open("Keep this project going.")',
        )
    )
    inference.enqueue_response("The workspace is open.")
    inference.answer_when(
        r"{\"opening\": {\"message_id\"", "Ready for the next request."
    )
    message = await post_directed_message(host, personal_id, "Start the project.")
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal_id,
        predicate=lambda state: any(
            note.text == "The workspace is open."
            and str(note.input_message_id) == message
            for note in state.code_runs.notes
        ),
        what="Personal to finish opening the workspace",
    )
    (workspace_id,) = _children(host, personal_id)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace_id,
        predicate=lambda state: any(
            note.text == "Ready for the next request." for note in state.code_runs.notes
        ),
        what="the workspace to wait for its next request",
    )
    return personal_id, workspace_id


async def test_a_builtin_source_change_repins_at_start_and_every_context_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    shipped = canonical_builtin_plugin_packages()
    earlier = builtins_with_edited_source(tmp_path / "earlier", shipped, _EDITED)
    store = tmp_path / "instance"
    monkeypatch.setattr(
        application_host, "shipped_builtin_plugin_packages", lambda: earlier
    )
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            personal_id, workspace_id = await _personal_with_open_workspace(
                host, inference
            )
        before = _stored_context(store, personal_id)
        assert {
            name
            for name, digest in _pins(before).items()
            if digest
            != next(
                str(item.content_digest)
                for item in shipped
                if item.manifest.name == name
            )
        } == _EDITED

        monkeypatch.setattr(
            application_host, "shipped_builtin_plugin_packages", lambda: shipped
        )
        async with open_lane_host(store) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            assert personal.json()["context_id"] == personal_id
            progress = await host.http.get(
                f"/ui-api/v1/contexts/{workspace_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            attention = await host.http.get("/ui-api/v1/diagnostics/attention")
            assert attention.status_code == 200, attention.text
        after = _stored_context(store, personal_id)
        assert _pins(after) == {
            str(item.manifest.name): str(item.content_digest) for item in shipped
        }
        assert after.record.revision == before.record.revision + 1
        assert after.log_position == before.log_position + 1
        assert after.operations.operations == before.operations.operations
        assert after.record.instructions == before.record.instructions
        assert (
            after.record.declarations.permissions
            == before.record.declarations.permissions
        )

        async with open_lane_host(store) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
        assert _stored_context(store, personal_id).log_position == after.log_position


async def test_a_builtin_the_host_no_longer_ships_is_released_and_every_context_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    shipped = canonical_builtin_plugin_packages()
    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            personal_id, workspace_id = await _personal_with_open_workspace(
                host, inference
            )
        before = _stored_context(store, personal_id)
        assert "weixin" in _pins(before)

        without_weixin = tuple(
            item for item in shipped if item.manifest.name != "weixin"
        )
        monkeypatch.setattr(
            application_host,
            "shipped_builtin_plugin_packages",
            lambda: without_weixin,
        )
        async with open_lane_host(store) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            progress = await host.http.get(
                f"/ui-api/v1/contexts/{workspace_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            attention = await host.http.get("/ui-api/v1/diagnostics/attention")
            assert attention.status_code == 200, attention.text
            assert not [
                group
                for group in attention.json()
                if group["kind"] == "context_unavailable"
            ]
        after = _stored_context(store, personal_id)
        assert "weixin" not in _pins(after)
        assert set(_pins(after)) == set(_pins(before)) - {"weixin"}
        assert after.log_position == before.log_position + 1
        assert _released_in_history(store, personal_id) == [["weixin"]]

        async with open_lane_host(store) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
        assert _stored_context(store, personal_id).log_position == after.log_position


def _released_in_history(store: Path, context_id: str) -> list[list[str]]:
    path = context_store_path(store, ContextId(context_id))
    with sqlite_transaction(path) as connection:
        rows = connection.execute(
            "SELECT data_json FROM message_log "
            "WHERE name = 'context.builtin_plugins_upgraded' ORDER BY seq"
        ).fetchall()
    return [
        [
            item["name"]
            for item in json.loads(decode_payload_bytes(data_json)).get("releases", [])
        ]
        for (data_json,) in rows
    ]


def _write_package(root: Path, version: str) -> bytes:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "ledger",
                "version": version,
                "description": "A ledger Personal keeps.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return build_canonical_plugin_package(root).content


def _pin_an_absent_version(store: Path, context_id: str) -> None:
    """Point the Context's ledger binding at a version the Catalog never held."""

    path = context_store_path(store, ContextId(context_id))
    with sqlite_transaction(path) as connection:
        rows = connection.execute(
            "SELECT partition, record_key, payload_json FROM actor_state_record"
        ).fetchall()
        changed: list[str] = []

        def repin(value: object, partition: str) -> None:
            if isinstance(value, dict):
                if value.get("name") == "ledger" and value.get("version") == "1.0.0":
                    value["version"] = "0.9.0"
                    changed.append(partition)
                for item in value.values():
                    repin(item, partition)
            elif isinstance(value, list):
                for item in value:
                    repin(item, partition)

        for partition, key, payload_json in rows:
            record = json.loads(unpack_record_payload(payload_json))
            before = len(changed)
            repin(record, partition)
            if len(changed) == before:
                continue
            rewritten = canonical_json(record)
            connection.execute(
                "UPDATE actor_state_record SET record_key = ?, payload_json = ?, "
                "payload_sha256 = ? WHERE partition = ? AND record_key = ?",
                (
                    key.replace("ledger\x001.0.0\x00", "ledger\x000.9.0\x00"),
                    rewritten,
                    sha256(rewritten.encode()).hexdigest(),
                    partition,
                    key,
                ),
            )
        assert changed, [row[0] for row in rows]


async def test_a_context_whose_package_is_gone_fails_loudly_with_its_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ()) as inference:
        async with open_lane_host(store) as host:
            personal_id, workspace_id = await _personal_with_open_workspace(
                host, inference
            )
            admitted = await host.http.post(
                "/ui-api/v1/plugins/package",
                files={
                    "file": (
                        "package.zip",
                        _write_package(tmp_path / "ledger", "1.0.0"),
                        "application/zip",
                    )
                },
                headers={"Idempotency-Key": "admit-ledger"},
            )
            assert admitted.status_code == 200, admitted.text
            plugins = await host.http.get(f"/ui-api/v1/contexts/{personal_id}/plugins")
            assert plugins.status_code == 200, plugins.text
            bound = await host.http.patch(
                f"/ui-api/v1/contexts/{personal_id}/plugins/ledger/binding",
                json={
                    "expected_revision": plugins.json()["revision"],
                    "decision": "bind",
                    "version": "1.0.0",
                },
                headers={"Idempotency-Key": "bind-ledger"},
            )
            assert bound.status_code == 200, bound.text
        # The Catalog holds ledger at another version, so re-admitting the
        # exact package recovers the pin and it stays a loud failure.
        _pin_an_absent_version(store, personal_id)
        records = []
        sink = logger.add(records.append, level="ERROR")
        try:
            await _observe_unavailable(store, personal_id, workspace_id)
        finally:
            logger.remove(sink)
    owner_failures = [
        message
        for message in records
        if personal_id in message and message.record["exception"] is not None
    ]
    assert len(owner_failures) == 1, records


async def _observe_unavailable(
    store: Path, personal_id: str, workspace_id: str
) -> None:
    async with open_lane_host(store) as host:
        personal = await host.http.get("/ui-api/v1/personal-context")
        assert personal.status_code == 503, personal.text
        detail = personal.json()["detail"]["detail"]
        assert detail == {
            "context_id": personal_id,
            "cause": "definition_pin_unavailable",
            "plugins": ["ledger"],
        }
        again = await host.http.get("/ui-api/v1/personal-context")
        assert again.json()["detail"]["detail"] == detail

        # The workspace's own owner opens; only its parent is down.
        progress = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}/progress")
        assert progress.status_code == 200, progress.text

        sources = await host.http.get("/ui-api/v1/attention")
        assert sources.status_code == 200, sources.text
        rows = {row["context_id"]: row for row in sources.json()["sources"]}
        assert rows[workspace_id]["availability"] == "available"
        assert rows[personal_id]["availability"] == "unavailable"
        assert rows[personal_id]["unavailable_context_id"] == personal_id
        assert rows[personal_id]["unavailable_cause"] == "definition_pin_unavailable"
        assert rows[personal_id]["unavailable_plugins"] == ["ledger"]

        attention = await host.http.get("/ui-api/v1/diagnostics/attention")
        assert attention.status_code == 200, attention.text
        unavailable = {
            group["context_id"]: group
            for group in attention.json()
            if group["kind"] == "context_unavailable"
        }
        assert unavailable[personal_id]["cause"] == "definition_pin_unavailable"
        assert unavailable[personal_id]["plugins"] == ["ledger"]
        assert set(unavailable) == {personal_id}
