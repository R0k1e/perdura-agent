"""Behavior tests for the Codex App Server external protocol boundary."""

from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.builtin_plugins import load_builtin_plugin
from helpers.granted_objects import granted
from helpers.host_environment import real_host_execution_snapshot
from helpers.json_narrowing import as_dict
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
    IMProfileOwner,
)
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.abi.plugin.runtime_settings import (
    CodexAppDeclaration,
    CodexAppPackageServer,
    PluginConfigValueSource,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.process.host_cli import HostCliExecutor
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.mcp.codex_app_server import CodexAppServerSession
from perdura.primitive.identities import ContextId, InstanceId, OperationId, RunId

APP_ID = "asdk_app_fixturelinear"


def _host_cli_executor(process_registry: ProcessRegistry) -> HostCliExecutor:
    return HostCliExecutor(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        process_registry=process_registry,
    )


@dataclass(frozen=True)
class _LinearRuntimeConfiguration:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "tool-mcp"
        return {"servers": [], "credentials": []}

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {}

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return ()


class _RecordedOperations:
    def __init__(self) -> None:
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.completions: list[HandleCompletion] = []
        self.completed = anyio.Event()

    async def submit_handle_operation(
        self,
        submission: HandleOperationSubmission,
    ) -> None:
        self.submissions[submission.operation_id] = submission

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        del operation_id

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.completed.set()

    def handle_operation_record(self, operation_id: OperationId) -> None:
        del operation_id
        return None

    def handle_operation_records(self) -> tuple[()]:
        return ()


@pytest.mark.asyncio
async def test_codex_app_server_discovers_only_its_app_and_calls_real_stdio_process(
    process_registry: ProcessRegistry,
) -> None:
    repository_root = Path(__file__).resolve().parents[5]
    fixture = repository_root / "packages/perdura/tests/fixtures/codex_app_server.py"

    async with CodexAppServerSession.open(
        app_id=APP_ID,
        host_cli_executor=_host_cli_executor(process_registry),
        executable=sys.executable,
        executable_args=(str(fixture),),
        timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    ) as session:
        await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool(
            "linear.list_teams",
            {"limit": 1, "includeArchived": False},
        )

    assert [tool["name"] for tool in tools] == ["linear.list_teams"]
    assert tools[0]["inputSchema"]["required"] == ["limit", "includeArchived"]
    assert tools[0]["annotations"]["idempotentHint"] is True
    assert result.is_error is False
    assert result.structured_content == {"teams": [{"id": "team-1", "name": "R0k1e"}]}
    assert result.content == (
        {
            "type": "text",
            "text": '{"teams":[{"id":"team-1","name":"R0k1e"}]}',
        },
    )


@pytest.mark.asyncio
async def test_codex_app_server_reports_missing_app_without_fallback(
    process_registry: ProcessRegistry,
) -> None:
    repository_root = Path(__file__).resolve().parents[5]
    fixture = repository_root / "packages/perdura/tests/fixtures/codex_app_server.py"

    with pytest.raises(RuntimeError, match="cannot resolve package AppID"):
        async with CodexAppServerSession.open(
            app_id=APP_ID,
            host_cli_executor=_host_cli_executor(process_registry),
            executable=sys.executable,
            executable_args=(str(fixture), "--mode", "missing-app"),
            timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        ) as session:
            await session.initialize()


@pytest.mark.asyncio
async def test_codex_app_server_timeout_reaps_the_owned_process(
    process_registry: ProcessRegistry,
) -> None:
    repository_root = Path(__file__).resolve().parents[5]
    fixture = repository_root / "packages/perdura/tests/fixtures/codex_app_server.py"

    with pytest.raises(TimeoutError):
        # product-budget: the session request deadline is the behaviour under test
        async with CodexAppServerSession.open(
            app_id=APP_ID,
            host_cli_executor=_host_cli_executor(process_registry),
            executable=sys.executable,
            executable_args=(str(fixture), "--mode", "timeout"),
            timeout_seconds=0.05,
        ) as session:
            await session.initialize()


@pytest.mark.asyncio
async def test_codex_app_server_error_redacts_connector_message(
    process_registry: ProcessRegistry,
) -> None:
    repository_root = Path(__file__).resolve().parents[5]
    fixture = repository_root / "packages/perdura/tests/fixtures/codex_app_server.py"

    async with CodexAppServerSession.open(
        app_id=APP_ID,
        host_cli_executor=_host_cli_executor(process_registry),
        executable=sys.executable,
        executable_args=(str(fixture), "--mode", "secret-error"),
        timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    ) as session:
        await session.initialize()
        with pytest.raises(RuntimeError) as captured:
            await session.call_tool(
                "linear.list_teams",
                {"limit": 1, "includeArchived": False},
            )

    _value_to_redact_1 = "fixture-secret-token"
    assert _value_to_redact_1 not in str(captured.value)
    assert "method='mcpServer/tool/call'" in str(captured.value)


@pytest.mark.asyncio
async def test_linear_app_runs_through_existing_mcp_driver_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
) -> None:
    repository_root = Path(__file__).resolve().parents[5]
    fixture = repository_root / "packages/perdura/tests/fixtures/codex_app_server.py"
    executable = tmp_path / "codex"
    executable.write_text(
        "#!/bin/sh\n"
        f"exec uv run --no-sync --project {shlex.quote(str(repository_root))} python "
        f"{shlex.quote(str(fixture))}\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    runtime_config = _LinearRuntimeConfiguration()
    package_server = CodexAppPackageServer(
        plugin_name="linear",
        declaration=CodexAppDeclaration(app_key="linear", app_id=APP_ID),
        owner=IMProfileOwner.context(ContextId("context-linear")),
    )
    operations = _RecordedOperations()

    async def resolve_runtime_config(name: str) -> ToolRuntimeConfigServicePort:
        assert name == "tool-mcp"
        return runtime_config

    async def resolve_package_mcp_servers() -> tuple[CodexAppPackageServer, ...]:
        return (package_server,)

    owner = ContextId("context-linear")
    target = McpServerPermissionObject(
        instance_id=InstanceId("instance-linear"),
        owner=package_server.owner,
        name=package_server.connect_id,
        endpoint_identity=json.dumps(
            {"transport": "codex-app", "app_id": package_server.declaration.app_id},
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Call the declared synthetic Linear App",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(
                    ObjectPermissionRule(
                        id="linear-app",
                        object=target,
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        owner_context_id=owner,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    ),
                )
            )
        ),
    )

    class CurrentLineage:
        async def lineage(self, context_id: ContextId) -> ContextLineage:
            assert context_id == owner
            return ContextLineage(nodes=(record,))

    live = ContextLivePermissions(owner, CurrentLineage())

    async def require_permissions(
        requirements,
        *,
        ownership=(),
        refusal_aliases=(),
        reason=None,
        disclosure=None,
    ):
        decision = await live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)
        return granted(requirements)

    context = MagicMock(
        spec=StepKernelCtx,
        run_id=RunId("run-linear"),
        context_id=ContextId("context-linear"),
        resolve_runtime_config=resolve_runtime_config,
        resolve_package_mcp_servers=resolve_package_mcp_servers,
        run_owned_operations=operations,
        private_root=tmp_path,
        instance_id="instance-linear",
        require_permissions=require_permissions,
        live_permissions=live,
    )
    drivers = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    status = load_builtin_plugin(
        PluginContext(
            plugin_name="tool-mcp",
            registry=PluginRegistry(),
            driver_registry=drivers,
            egress=host_configured_egress,
            shell_runtime=replace(
                default_shell_runtime_services(process_registry=process_registry),
                host_cli_executor=_host_cli_executor(process_registry),
            ),
        ),
        "tool-mcp",
    )
    assert status.status is PluginLoadStatus.LOADED, status.error
    registrar = drivers.require_execution_registrar(
        "mcp.connect", scope=INSTANCE_CONTRIBUTION_OWNER
    )
    mcp_operations = {
        item.name: partial(invoke_prepared_mcp, item) for item in registrar.ops()
    }

    connected = as_dict(
        await mcp_operations["mcp.connect"]({"connect_id": "linear/linear"}, context),
        description="Codex App session",
    )
    session_id = str(connected["session_id"])
    tools = await mcp_operations["mcp.list"](
        {"server_name": "linear/linear", "session_id": session_id},
        context,
    )
    assert isinstance(tools, list)
    submitted = await mcp_operations["mcp.call"](
        {
            "server_name": "linear/linear",
            "session_id": session_id,
            "tool": "linear.list_teams",
            "arguments": {"limit": 1, "includeArchived": False},
        },
        context,
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await operations.completed.wait()
    await mcp_operations["mcp.close"](
        {"server_name": "linear/linear", "session_id": session_id},
        context,
    )

    assert [tool["name"] for tool in tools] == ["linear.list_teams"]
    assert (
        as_dict(submitted, description="Codex App call")["tool"] == "linear.list_teams"
    )
    assert len(operations.submissions) == 1
    assert len(operations.completions) == 1
    completion = operations.completions[0]
    assert isinstance(completion, HandleCompletionWithResult)
    assert completion.status.value == "succeeded"
    assert completion.result.value == {
        "content": [
            {
                "type": "structured",
                "structured": {"teams": [{"id": "team-1", "name": "R0k1e"}]},
            }
        ]
    }


pytestmark = pytest.mark.contract_family("runtime.provider")
