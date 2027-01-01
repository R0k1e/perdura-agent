"""Every inference is told which MCP servers are effective and whether each can be called."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import SCRIPTED_MODEL_ID, scripted_inference
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

pytestmark = pytest.mark.anyio

_SECRET_VALUE = "Bearer super-secret-mcp-token-value-991"  # pragma: allowlist secret
_HEADER_NAME = "X-Private-Route-Header"
_HEADER_VALUE = "private-header-value-773"  # pragma: allowlist secret
_CMD_ARG = "--private-launch-flag=arg-value-554"  # pragma: allowlist secret
_UNREACHABLE_URL = "http://127.0.0.1:1/mcp"


def _plugin_package(root: Path) -> Path:
    marker = root / ".claude-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {
                "name": "connector",
                "version": "1.0.0",
                "description": "Connector package with MCP servers.",
            }
        ),
        encoding="utf-8",
    )
    (root / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "cloud": {
                        "type": "streamable-http",
                        "url": _UNREACHABLE_URL,
                    },
                    "local": {
                        "command": "stub-mcp-binary",
                        "args": [_CMD_ARG],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return root


def _user_text(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return "\n".join(
        message["content"]
        for message in messages
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    )


def _agent_segment(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    first_user = next(
        message["content"]
        for message in messages
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    )
    return first_user.split("\n\n[Standing context]", 1)[0]


def _section_lines(payload: object, heading: str) -> tuple[str, ...]:
    assert isinstance(payload, dict)
    marker = f"[{heading}]\n"
    return tuple(
        line
        for message in payload["messages"]
        if message["role"] == "user" and isinstance(message["content"], str)
        for section in message["content"].split(marker)[1:]
        for line in section.split("\n\n", 1)[0].splitlines()
    )


async def _patch_mcp_config(
    host: LaneHost,
    context_id: str,
    *,
    values: dict[str, object],
    key: str,
) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    updated = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": values,
            "removals": [],
        },
        headers=headers(key, key),
    )
    assert updated.status_code == 200, updated.text


async def _bind_secret(
    host: LaneHost,
    context_id: str,
    *,
    name: str,
    value: str,
    key: str,
) -> None:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    bound = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{name}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": value,
        },
        headers=headers(key, key),
    )
    assert bound.status_code == 200, bound.text


async def _remove_secret(
    host: LaneHost,
    context_id: str,
    *,
    name: str,
    key: str,
) -> None:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    removed = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{name}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "disable",
        },
        headers=headers(key, key),
    )
    assert removed.status_code == 200, removed.text


async def test_effective_mcp_servers_are_listed_stable_and_updated_on_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = (
        "Opening.",
        "First.",
        "Second.",
        "Third.",
        "Fourth.",
        "Fifth.",
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Use MCP servers when helpful.",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                    sandbox=SandboxMode.FULL_ACCESS,
                    plugins=[_plugin_package(tmp_path / "connector")],
                ),
            ),
            idempotency_key=IdempotencyKey("mcp-prompt-listing"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        opened = await wait_for_context_completion(host.sdk, SDKContextId(context_id))
        assert isinstance(opened, Success), opened

        # Bind CRM_TOKEN so the configuration accepts the secret reference, then
        # configure tool-mcp with a callable stdio server and a remote HTTP server.
        await _bind_secret(
            host,
            context_id,
            name="CRM_TOKEN",
            value=_SECRET_VALUE,
            key="bind-crm-initial",
        )
        base_servers = [
            {
                "name": "notes",
                "transport": "stdio",
                "command": "stub-notes-server",
                "args": [_CMD_ARG],
                "env": {"NOTES_KEY": {"kind": "text", "value": _HEADER_VALUE}},
                "description": "Local workspace notes.",
            },
            {
                "name": "crm",
                "transport": "streamable-http",
                "url": _UNREACHABLE_URL,
                "headers": {
                    "Authorization": {
                        "kind": "opaque_secret_ref",
                        "name": "CRM_TOKEN",
                    },
                    _HEADER_NAME: {"kind": "text", "value": _HEADER_VALUE},
                },
                "description": "Customer records.",
            },
        ]
        await _patch_mcp_config(
            host,
            context_id,
            values={"servers": base_servers, "credentials": []},
            key="mcp-config-1",
        )

        # Turn 1 and Turn 2: nothing changes between turns -> cached section is identical.
        await converse(host, context_id, "First message.")
        await converse(host, context_id, "Second message.")

        # Turn 3: authorize package server connector/cloud via credentials binding.
        await _patch_mcp_config(
            host,
            context_id,
            values={
                "servers": base_servers,
                "credentials": [
                    {
                        "connect_id": "connector/cloud",
                        "headers": {
                            "Authorization": {
                                "kind": "opaque_secret_ref",
                                "name": "CRM_TOKEN",
                            }
                        },
                    }
                ],
            },
            key="mcp-config-2",
        )
        await converse(host, context_id, "Third message.")

        # Turn 4: remove CRM_TOKEN -> both crm and connector/cloud become not callable.
        await _remove_secret(
            host,
            context_id,
            name="CRM_TOKEN",
            key="remove-crm-token",
        )
        await converse(host, context_id, "Fourth message.")

        # Turn 5: re-bind CRM_TOKEN -> both crm and connector/cloud become callable again.
        await _bind_secret(
            host,
            context_id,
            name="CRM_TOKEN",
            value=_SECRET_VALUE,
            key="rebind-crm-token",
        )
        await converse(host, context_id, "Fifth message.")

        payloads = list(inference.received_payloads)

    opening = payloads[0]
    turn1, turn2, turn3, turn4, turn5 = payloads[-5:]

    # Opening inference already lists the plugin package's MCP servers before any config patch.
    opening_lines = _section_lines(opening, "MCP servers")
    assert "connector/local" in opening_lines, opening_lines
    assert "connector/cloud (waiting for authorization)" in opening_lines, opening_lines

    # One place names them; nothing else in the request repeats it.
    everything = json.dumps(turn1, ensure_ascii=False)
    for named_once in (
        "Local workspace notes.",
        "Customer records.",
        "connector/local",
    ):
        assert everything.count(named_once) == 1, named_once

    # Turn 1 lists tool-mcp and plugin package servers with descriptions and callable state.
    t1_lines = _section_lines(turn1, "MCP servers")
    assert t1_lines[: len(opening_lines)] == opening_lines
    assert len(t1_lines) == len(opening_lines) + 2
    assert "notes: Local workspace notes." in t1_lines
    assert "crm: Customer records." in t1_lines
    assert "connector/local" in t1_lines
    assert "connector/cloud (waiting for authorization)" in t1_lines

    # No secret, header name/value, or command argument ever enters any prompt.
    for payload in payloads:
        rendered = _user_text(payload)
        assert _SECRET_VALUE not in rendered
        assert _HEADER_NAME not in rendered
        assert _HEADER_VALUE not in rendered
        assert _CMD_ARG not in rendered

    # Stability between turns when nothing changed (prompt cache stability).
    assert _section_lines(turn1, "MCP servers") == _section_lines(turn2, "MCP servers")
    assert _agent_segment(turn1) == _agent_segment(turn2)

    # Turn 3: after authorizing connector/cloud, it drops (waiting for authorization).
    t3_lines = _section_lines(turn3, "MCP servers")[len(t1_lines) :]
    assert t3_lines == ("connector/cloud",)
    assert "connector/cloud (waiting for authorization)" not in t3_lines

    # Turn 4: after removing CRM_TOKEN, both crm and connector/cloud become (waiting for authorization).
    t4_lines = _section_lines(turn4, "MCP servers")[len(t1_lines) + len(t3_lines) :]
    assert len(t4_lines) == 2
    assert "crm: Customer records. (waiting for authorization)" in t4_lines
    assert "connector/cloud (waiting for authorization)" in t4_lines

    # Turn 5: after re-binding CRM_TOKEN, both become callable again.
    t5_lines = _section_lines(turn5, "MCP servers")[
        len(t1_lines) + len(t3_lines) + len(t4_lines) :
    ]
    assert len(t5_lines) == 2
    assert "crm: Customer records." in t5_lines
    assert "connector/cloud" in t5_lines
    assert "crm: Customer records. (waiting for authorization)" not in t5_lines
    assert "connector/cloud (waiting for authorization)" not in t5_lines


async def test_eager_mcp_servers_do_not_contradict_or_duplicate_the_mcp_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, ("Okay.", "Again.")) as inference,
        open_lane_host(store_root) as host,
    ):
        context_id = await permitted_workspace_context(host)
        await _bind_secret(
            host,
            context_id,
            name="LOCKED_TOKEN",
            value=_SECRET_VALUE,
            key="bind-locked-token",
        )
        await _patch_mcp_config(
            host,
            context_id,
            values={
                "servers": [
                    {
                        "name": "ready",
                        "transport": "stdio",
                        "command": "stub-ready",
                        "description": "Ready local server.",
                    },
                    {
                        "name": "locked",
                        "transport": "streamable-http",
                        "url": _UNREACHABLE_URL,
                        "headers": {
                            "Authorization": {
                                "kind": "opaque_secret_ref",
                                "name": "LOCKED_TOKEN",
                            }
                        },
                        "description": "Locked remote server.",
                    },
                ],
                "credentials": [],
                "mcp_eager_activation": True,
            },
            key="mcp-eager-config",
        )
        await _remove_secret(
            host,
            context_id,
            name="LOCKED_TOKEN",
            key="remove-locked-token",
        )
        await converse(host, context_id, "Check servers.")
        payload = inference.received_payloads[-1]

    ahead = _section_lines(payload, "MCP servers connected ahead")
    listed = _section_lines(payload, "MCP servers")

    # Callable eager server is only in [MCP servers connected ahead], not duplicated.
    assert any("MCP server 'ready'" in line for line in ahead), ahead
    assert not any(line.startswith("ready") for line in listed), listed

    # Not-callable server is only in [MCP servers] as (waiting for authorization), never promised to connect ahead.
    assert any(
        line == "locked: Locked remote server. (waiting for authorization)"
        for line in listed
    ), listed
    assert not any("MCP server 'locked'" in line for line in ahead), ahead


async def test_mcp_list_bounds_count_and_preserves_not_callable_on_long_descriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, ("Okay.",) * 5) as inference,
        open_lane_host(store_root) as host,
    ):
        context_id = await permitted_workspace_context(host)
        await _bind_secret(
            host,
            context_id,
            name="MISSING_SECRET",
            value=_SECRET_VALUE,
            key="bind-missing-secret",
        )
        many_servers = [
            {
                "name": f"srv-{index:02}",
                "transport": "streamable-http",
                "url": _UNREACHABLE_URL,
                "headers": {
                    "Authorization": {
                        "kind": "opaque_secret_ref",
                        "name": "MISSING_SECRET",
                    }
                },
                "description": f"Long description for srv-{index:02}. " * 25,
            }
            for index in range(28)
        ]
        await _patch_mcp_config(
            host,
            context_id,
            values={"servers": many_servers, "credentials": []},
            key="mcp-many-config",
        )
        await converse(host, context_id, "Which servers are listed?")
        initial = inference.received_payloads[-1]
        first = {**many_servers[0], "name": "ahead"}
        await _patch_mcp_config(
            host,
            context_id,
            values={"servers": [first, *many_servers], "credentials": []},
            key="mcp-insert-first",
        )
        await converse(host, context_id, "What changed after the insertion?")
        displaced = inference.received_payloads[-1]
        await _patch_mcp_config(
            host,
            context_id,
            values={"servers": many_servers, "credentials": []},
            key="mcp-remove-first",
        )
        await converse(host, context_id, "What changed after removal?")
        restored = inference.received_payloads[-1]
        await _remove_secret(
            host,
            context_id,
            name="MISSING_SECRET",
            key="remove-missing-secret",
        )
        await converse(host, context_id, "Check bounded list.")
        payload = inference.received_payloads[-1]

    listed = _section_lines(payload, "MCP servers")[
        len(_section_lines(restored, "MCP servers")) :
    ]
    entries = [line for line in listed if re.match(r"^srv-\d{2}:", line)]
    assert len(entries) == 24
    assert all(line.endswith("… (waiting for authorization)") for line in entries), (
        entries[0]
    )
    assert all(len(line) <= 320 for line in entries)
    assert any(
        line.startswith("4 more: ") for line in _section_lines(payload, "MCP servers")
    ), listed
    first_lines = _section_lines(initial, "MCP servers")
    assert any(line.startswith("4 more: ") for line in first_lines)
    displaced_lines = _section_lines(displaced, "MCP servers")[len(first_lines) :]
    restored_lines = _section_lines(restored, "MCP servers")[
        len(first_lines) + len(displaced_lines) :
    ]
    assert any(line.startswith("5 more: ") for line in displaced_lines)
    assert any(line.startswith("4 more: ") for line in restored_lines)
    (last,) = [line for line in first_lines if line.startswith("srv-23:")]
    assert [line for line in restored_lines if line.startswith("srv-23:")] == [last]
    assert (
        _agent_segment(initial) == _agent_segment(displaced) == _agent_segment(restored)
    )
    statuses = re.findall(r"\[MCP servers\] (srv-23|ahead) (\w+)", _user_text(restored))
    assert statuses == [("srv-23", "unlisted"), ("ahead", "withdrawn")]
