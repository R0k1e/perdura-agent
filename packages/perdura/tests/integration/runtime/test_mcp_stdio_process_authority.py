"""The public MCP driver owns stdio through the existing Host process authority."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module
from helpers.mcp_component_authority import bind_component_authority
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from mcp.shared.exceptions import McpError
from perdura.abi.context import ContextRevision
from perdura.abi.execution.process_environment import (
    EnvironmentBoundaryError,
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import McpServerPermissionObject
from perdura.abi.plugin.runtime_settings import MCPServerConfig
from perdura.abi.tool.handle_ready import HandleCompletion, HandleCompletionWithResult
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.process.host_cli import HostCliExecutableUnavailable, HostCliExecutor
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.primitive.identities import ContextId, InstanceId, RunId


async def _invoke_mcp(driver, operation, arguments, context):
    registration = next(item for item in driver.ops() if item.name == operation)
    return await invoke_prepared_mcp(registration, arguments, context)


_SERVER_NAME = "stdio-probe"
_SERVER_SOURCE = """\
import json
import os
import sys

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if "id" not in request:
        continue
    if method == "initialize":
        if "--exit" in sys.argv:
            sys.exit(7)
        if "--stall" in sys.argv:
            continue
        result = {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "stdio-probe", "version": "1.0"},
        }
    elif method == "tools/list":
        result = {"tools": [{
            "name": "probe", "inputSchema": {"type": "object"},
        }]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "probe:" + json.dumps({
            "pid": os.getpid(), "cwd": os.getcwd(),
            "environment": {name: os.environ.get(name) for name in (
                "LC_PERDURA_PROBE", "HOST_MARKER", "INVOCATION_VALUE",
                "PERDURA_INSTANCE_DIR",
            )},
            "payload": "x" * request["params"]["arguments"].get("size", 0),
        }, sort_keys=True)}]}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


class _Operations:
    def __init__(self) -> None:
        self.completed = asyncio.Event()
        self.completions: list[HandleCompletion] = []

    async def submit_handle_operation(self, submission: object) -> None:
        del submission

    async def record_handle_operation_started(self, operation_id: object) -> None:
        del operation_id

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.completed.set()


class _ObservedExecutor(HostCliExecutor):
    def __init__(self, *, process_registry: ProcessRegistry, home: Path) -> None:
        super().__init__(
            host_environment=capture_host_execution_snapshot(
                {
                    "PATH": str(Path(sys.executable).parent),
                    "HOME": str(home),
                    "LC_PERDURA_PROBE": "frozen-startup-value",
                    "HOST_MARKER": "frozen-startup-value",
                    "PERDURA_INSTANCE_DIR": str(home / "instance"),
                }
            ),
            host_execution=HostExecutionPolicy(),
            process_registry=process_registry,
        )
        self.spawned = asyncio.Event()
        self.process: ManagedProcess | None = None

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        cwd: str | None = None,
        invocation: Mapping[str, str] | None = None,
        stdin: int | None = asyncio.subprocess.PIPE,
        stdout: int | None = asyncio.subprocess.PIPE,
        stderr: int | None = asyncio.subprocess.DEVNULL,
        new_session: bool = True,
    ) -> ManagedProcess:
        self.process = await super().spawn(
            argv,
            cwd=cwd,
            invocation=invocation,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
        )
        self.spawned.set()
        return self.process


def _driver_context(
    tmp_path: Path,
    *,
    env: dict[str, str] | None = None,
    stall: bool = False,
    exit_on_initialize: bool = False,
    relative_executable: bool = False,
) -> SimpleNamespace:
    script = tmp_path / "server.py"
    script.write_text(_SERVER_SOURCE, encoding="utf-8")
    executable = Path(sys.executable)
    if relative_executable:
        (tmp_path / "python-server").symlink_to(executable)
    config = ProjectedRuntimeConfigService(
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key=_SERVER_NAME,
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("stdio-context"), revision=0
                ),
            ),
        ),
        payload={
            "servers": [
                {
                    "name": _SERVER_NAME,
                    "command": "./python-server"
                    if relative_executable
                    else str(executable),
                    "args": [
                        "-u",
                        str(script),
                        *(["--stall"] if stall else []),
                        *(["--exit"] if exit_on_initialize else []),
                    ],
                    "cwd": str(tmp_path),
                    "env": {
                        name: {"kind": "text", "value": value}
                        for name, value in (
                            env or {"INVOCATION_VALUE": "configured-value"}
                        ).items()
                    },
                    "connect_timeout_ms": 10_000,
                }
            ],
        },
    )
    context = SimpleNamespace(
        instance_id=InstanceId("stdio-instance"),
        context_id=ContextId("stdio-context"),
        run_id=RunId("stdio-run"),
        private_root=tmp_path / "private",
        resolve_runtime_config=AsyncMock(return_value=config),
        resolve_package_mcp_servers=AsyncMock(return_value=()),
        run_owned_operations=_Operations(),
    )
    declaration = MCPServerConfig.model_validate(config.payload["servers"][0])
    bind_component_authority(
        context,
        targets=(
            McpServerPermissionObject(
                instance_id=context.instance_id,
                owner=IMProfileOwner.context(context.context_id),
                name=_SERVER_NAME,
                endpoint_identity=prepare_mcp_stdio_endpoint(declaration),
            ),
        ),
    )
    return context


@pytest.mark.asyncio
@pytest.mark.parametrize("relative_executable", [False, True])
async def test_stdio_connect_call_and_close_share_the_frozen_host_authority(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    relative_executable: bool,
) -> None:
    executor = _ObservedExecutor(process_registry=process_registry, home=tmp_path)
    context = _driver_context(tmp_path, relative_executable=relative_executable)
    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
        host_cli_executor=executor,
    )
    monkeypatch.setenv("LC_PERDURA_PROBE", "later-live-value")
    monkeypatch.setenv("HOST_MARKER", "later-live-value")
    connection = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": _SERVER_NAME}, context
    )
    session_id = str(connection["session_id"])
    identity = {"server_name": _SERVER_NAME, "session_id": session_id}
    try:
        listed = await _invoke_mcp(driver, "mcp.list", identity, context)
        assert isinstance(listed, list)
        assert [tool["name"] for tool in listed] == ["probe"]
        assert process_registry.live_count == 1
        await _invoke_mcp(
            driver,
            "mcp.call",
            {**identity, "tool": "probe", "arguments": {"size": 131_072}},
            context,
        )
        await asyncio.wait_for(
            context.run_owned_operations.completed.wait(),
            RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
        completion = context.run_owned_operations.completions[0]
        assert isinstance(completion, HandleCompletionWithResult)
        text = completion.result.value["content"][0]["text"]
        observed = json.loads(text.removeprefix("probe:"))
        assert process_registry.live_identities() == (observed["pid"],)
        assert observed["cwd"] == str(tmp_path.resolve())
        # Host CLI children, an MCP stdio server among them, receive the Task
        # environment allowlist from the frozen startup snapshot. LC_* is on
        # that allowlist, so it shows the frozen value. A name outside the
        # allowlist does not, and a Host-only control name stays out.
        assert observed["environment"] == {
            "LC_PERDURA_PROBE": "frozen-startup-value",
            "HOST_MARKER": None,
            "INVOCATION_VALUE": "configured-value",
            "PERDURA_INSTANCE_DIR": None,
        }
        assert observed["payload"] == "x" * 131_072
    finally:
        await _invoke_mcp(
            driver,
            "mcp.close",
            {"server_name": _SERVER_NAME, "session_id": session_id},
            context,
        )
        await driver.release_context(context.context_id)
    assert process_registry.live_count == 0
    assert executor.process is not None
    assert executor.process.returncode is not None


@pytest.mark.asyncio
async def test_stdio_connect_refuses_root_before_starting_a_server(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    executor = _ObservedExecutor(process_registry=process_registry, home=tmp_path)
    context = _driver_context(tmp_path)
    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
        host_cli_executor=executor,
    )
    with pytest.raises(HostCliExecutableUnavailable):
        connection = await _invoke_mcp(
            driver, "mcp.connect", {"connect_id": _SERVER_NAME}, context
        )
        await _invoke_mcp(
            driver,
            "mcp.close",
            {"server_name": _SERVER_NAME, "session_id": str(connection["session_id"])},
            context,
        )
    assert process_registry.live_count == 0


@pytest.mark.asyncio
async def test_stdio_connect_refuses_runtime_owned_environment_before_spawn(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    executor = _ObservedExecutor(process_registry=process_registry, home=tmp_path)
    context = _driver_context(tmp_path, env={"PERDURA_RUNTIME_IDENTITY": "forged"})
    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
        host_cli_executor=executor,
    )
    with pytest.raises(EnvironmentBoundaryError, match="runtime-owned"):
        connection = await _invoke_mcp(
            driver, "mcp.connect", {"connect_id": _SERVER_NAME}, context
        )
        await _invoke_mcp(
            driver,
            "mcp.close",
            {"server_name": _SERVER_NAME, "session_id": str(connection["session_id"])},
            context,
        )
    assert process_registry.live_count == 0


@pytest.mark.asyncio
async def test_cancelling_stdio_connect_reaps_the_registered_server(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    executor = _ObservedExecutor(process_registry=process_registry, home=tmp_path)
    context = _driver_context(tmp_path, stall=True)
    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
        host_cli_executor=executor,
    )
    connecting = asyncio.create_task(
        _invoke_mcp(driver, "mcp.connect", {"connect_id": _SERVER_NAME}, context)
    )
    try:
        await asyncio.wait_for(
            executor.spawned.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert process_registry.live_count == 1
    finally:
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
    assert process_registry.live_count == 0
    assert executor.process is not None
    assert executor.process.returncode is not None


@pytest.mark.asyncio
async def test_stdio_initialization_failure_releases_its_registered_process(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    executor = _ObservedExecutor(process_registry=process_registry, home=tmp_path)
    context = _driver_context(tmp_path, exit_on_initialize=True)
    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
        implementations=builtin_implementations("tool-mcp"),
        host_cli_executor=executor,
    )
    with pytest.raises(McpError, match="Connection closed"):
        await _invoke_mcp(driver, "mcp.connect", {"connect_id": _SERVER_NAME}, context)
    assert process_registry.live_count == 0
    assert executor.process is not None
    assert executor.process.returncode == 7


pytestmark = pytest.mark.contract_family("runtime.mcp")
