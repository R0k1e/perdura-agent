"""Real MCP connections made ahead of a Context's first native code."""

from __future__ import annotations

from ast import literal_eval
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    code_tool_turn,
    reserve_local_port,
    scripted_inference,
)
from mcp.server.fastmcp import FastMCP
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.plugins.builtin.mcp.driver import render_json_schema
from perdura.primitive.identities import ContextId
from pydantic import BaseModel

_SERVER = "release"
_TOOL = "release_status"


class _ReleaseStatus(BaseModel):
    project: str
    released: bool


_RELEASE_STATUS_SCHEMA = render_json_schema(_ReleaseStatus.model_json_schema())


def _mcp_fixture() -> FastMCP:
    mcp = FastMCP("eager-mcp-fixture", stateless_http=True)

    @mcp.tool(name=_TOOL)
    def release_status(project: str) -> _ReleaseStatus:
        return _ReleaseStatus(project=project, released=True)

    return mcp


async def _configure_servers(
    host: LaneHost,
    context: str,
    *,
    servers: list[dict[str, object]],
    eager: bool,
) -> None:
    path = f"/ui-api/v1/contexts/{context}/plugins/tool-mcp/config"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    response = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": {
                "servers": servers,
                "mcp_eager_activation": eager,
            },
            "removals": [],
        },
        headers=headers("declare-server", "declare-server"),
    )
    assert response.status_code == 200, response.text


async def _configure(host: LaneHost, context: str, *, url: str, eager: bool) -> None:
    await _configure_servers(
        host,
        context,
        servers=[{"name": _SERVER, "transport": "streamable-http", "url": url}],
        eager=eager,
    )


async def _run_code(host: LaneHost, context: str, text: str) -> ContextView:
    server = host_server_state(host.app)
    before = len(
        (await view_context(server.services.runtime, ContextId(context))).code_run_ends
    )
    await converse(host, context, text)
    return await wait_for_context_state(
        server,
        context_id=context,
        predicate=lambda state: len(state.code_run_ends) > before,
        what=f"the code answering {text!r}",
    )


def _value(state: ContextView) -> object:
    settled = state.code_run_ends[-1]
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    assert settled.value_excerpt is not None
    return literal_eval(settled.value_excerpt)


def _request_text(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    parts = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            parts.append(content)
        else:
            parts.extend(str(block.get("text", "")) for block in content)
    return "\n".join(parts)


@asynccontextmanager
async def _configured_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, url: str, eager: bool, code: str
):
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Use the server.", code), "Done.", "Nothing more."),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await _configure(host, context, url=url, eager=eager)
            yield host, context, inference


@pytest.mark.anyio
async def test_the_connected_ahead_handle_reuses_its_session_and_projects_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = builtin_plugin_module("tool-mcp", "session_opener")
    open_session = sessions.open_external_tool_session
    opened = []

    def open_connection(config, **arguments):
        opened.append(config)
        return open_session(config, **arguments)

    monkeypatch.setattr(sessions, "open_external_tool_session", open_connection)
    code = """
rows = await mcp_release.list()
again = await mcp.connect('release')
(again.session_id == mcp_release.session_id, [row['name'] for row in rows], rows[0]['structured'])
"""
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _configured_context(
            tmp_path, monkeypatch, url=url, eager=True, code=code
        ) as (host, context, _):
            state = await _run_code(host, context, "List the release tools.")
    assert _value(state) == (True, [_TOOL], _RELEASE_STATUS_SCHEMA)
    assert len(opened) == 1
    assert state.namespace_view is not None
    observation = state.namespace_view.observed()
    (handle,) = tuple(
        item for item in observation.handles if item.public_path == "mcp_release"
    )
    assert handle.handle_type == "MCPHandle"
    assert handle.state.details["server_name"] == _SERVER
    assert frozenset(handle.state.details).isdisjoint(
        {"tools", "tool_count", "inputSchema", "input_schema"}
    )


@pytest.mark.anyio
async def test_unreachable_server_leaves_native_code_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = reserve_local_port()
    async with _configured_context(
        tmp_path,
        monkeypatch,
        url=f"http://127.0.0.1:{port}/mcp",
        eager=True,
        code="(6 * 7, 'mcp_release' in globals())",
    ) as (host, context, inference):
        state = await _run_code(host, context, "Continue the work.")
        assert _value(state) == (42, False)
        assert "did not connect ahead" in state.code_run_ends[-1].stdout_tail
        await converse(host, context, "What happened?")
        assert "mcp_release: MCP server 'release', did not connect" in _request_text(
            inference.received_payloads[-1]
        )


@pytest.mark.anyio
async def test_a_configured_lazy_server_is_not_connected_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _configured_context(
            tmp_path,
            monkeypatch,
            url=url,
            eager=False,
            code="'mcp_release' in globals()",
        ) as (host, context, inference):
            state = await _run_code(host, context, "Check the namespace.")
            assert _value(state) is False
            assert not any(
                operation.request.name == "mcp.connect"
                for operation in state.operations
            )
            await converse(host, context, "And now?")
            assert "[MCP servers connected ahead]" not in _request_text(
                inference.received_payloads[-1]
            )


@pytest.mark.anyio
async def test_one_unreachable_server_does_not_block_a_reachable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead_port = reserve_local_port()
    code = """
rows = await mcp_release.list()
('mcp_broken' in globals(), [row['name'] for row in rows])
"""
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (code_tool_turn("Use both servers.", code), "Done.", "Nothing more."),
        ) as inference:
            async with open_lane_host(tmp_path) as host:
                context = await permitted_workspace_context(host)
                await _configure_servers(
                    host,
                    context,
                    servers=[
                        {
                            "name": "broken",
                            "transport": "streamable-http",
                            "url": f"http://127.0.0.1:{dead_port}/mcp",
                        },
                        {
                            "name": _SERVER,
                            "transport": "streamable-http",
                            "url": url,
                        },
                    ],
                    eager=True,
                )
                state = await _run_code(host, context, "Check servers.")
                assert _value(state) == (False, [_TOOL])
                assert "did not connect ahead" in state.code_run_ends[-1].stdout_tail
                await converse(host, context, "Report status.")
                prompt = _request_text(inference.received_payloads[-1])
                assert "mcp_release: MCP server 'release', connected" in prompt
                assert "mcp_broken: MCP server 'broken', did not connect" in prompt


@pytest.mark.anyio
async def test_connect_id_not_resolving_to_one_server_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = """
try:
    await mcp.connect('unknown')
    result = 'unexpected'
except Exception as err:
    result = str(err)
result
"""
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _configured_context(
            tmp_path, monkeypatch, url=url, eager=False, code=code
        ) as (host, context, _):
            state = await _run_code(host, context, "Connect unknown server.")
    message = _value(state)
    assert isinstance(message, str)
    assert "MCP connection requires one exact configured server" in message


pytestmark = pytest.mark.contract_family("runtime.plugins")
