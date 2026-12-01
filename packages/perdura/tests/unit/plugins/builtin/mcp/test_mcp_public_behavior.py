"""Behavior contracts for the agent-visible MCP boundary.

These tests deliberately drive the public ``MCPTool``, Handle, and
kernel-operation surfaces.  They do not inspect driver registries, private
queues, or implementation call order.
"""

from __future__ import annotations

import asyncio
import base64
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.direct_tool_invoker import (
    OutcomeRecordingToolInvoker,
    direct_tool_invoker,
)
from helpers.granted_objects import granted
from helpers.mcp_sessions import FakeMcpSessionModule, invoke_prepared_mcp
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.execution.tool_invocation import ToolInvoker, set_tool_invoker
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.mcp_runtime import MCPRuntimeServerConfig
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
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
from perdura.abi.plugin.runtime_settings import MCPServerConfig, McpTransport
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.specification import ToolGist
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.plugins.builtin.mcp import driver as mcp_driver
from perdura.plugins.builtin.mcp.driver import (
    MCPDriver,
    MCPSessionClosed,
    MCPSessionResource,
)
from perdura.plugins.builtin.mcp.handles import (
    MCPCallHandle,
    MCPHandle,
    MCPListTool,
    MCPTool,
)
from perdura.plugins.builtin.mcp.identities import MCPSessionId
from perdura.plugins.builtin.mcp.sessions import ExternalToolCallResult
from perdura.primitive.identities import ContextId, InstanceId, OperationId
from pydantic import TypeAdapter

_SESSION_MODULE = FakeMcpSessionModule()

MCP_SERVER_NAME = "release"
MCP_TOOL_NAME = "release_status"


async def _invoke_mcp(
    driver: MCPDriver,
    operation: str,
    arguments: dict[str, object],
    context: StepKernelCtx,
) -> JsonValue:
    registration = next(item for item in driver.ops() if item.name == operation)
    return await invoke_prepared_mcp(registration, arguments, context)


@pytest.mark.asyncio
async def test_root_mcp_list_exposes_exact_connect_ids_before_connecting() -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(
        return_value=[
            {
                "connect_id": "toolmaze",
                "description": "ToolMaze MCP server",
                "origin": "ownerless",
                "plugin_name": None,
                "scope": "context",
                "status": "available",
            }
        ]
    )
    tool = MCPListTool()
    tool.setup(context)

    servers = await tool()

    assert servers == [
        {
            "connect_id": "toolmaze",
            "description": "ToolMaze MCP server",
            "origin": "ownerless",
            "plugin_name": None,
            "scope": "context",
            "status": "available",
        }
    ]


@pytest.mark.asyncio
async def test_every_list_row_has_the_same_five_keys() -> None:
    """MCP-ROW-001: the row's keys never depend on what the tool declared."""

    context = MagicMock()
    context.sys_call = AsyncMock(
        side_effect=[
            {"session_id": "session-1"},
            [
                {
                    "name": "release_status",
                    "description": "Read release status.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"verbose": {"type": "boolean"}},
                        "required": ["verbose"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {"state": {"type": "string"}},
                        "required": ["state"],
                    },
                    "annotations": {"idempotentHint": True},
                },
                {"name": "release_notes", "inputSchema": {"type": "object"}},
            ],
        ]
    )
    tool = MCPTool()
    tool.setup(context)

    handle = await tool.connect("release")
    context.namespace_ref = {"server": handle}
    set_sandbox_ctx(context)
    set_tool_invoker(direct_tool_invoker())
    try:
        raw_descriptors = await handle.list()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert isinstance(raw_descriptors, list)
    descriptors = TypeAdapter(list[JsonObject]).validate_python(raw_descriptors)
    assert descriptors[0]["name"] == "release_status"
    assert descriptors[0]["signature"] == (
        "await server.call('release_status', verbose: bool) -> MCPCallHandle"
    )
    row_keys = {"name", "description", "signature", "structured", "annotations"}
    assert [set(row) for row in descriptors] == [row_keys, row_keys]
    assert descriptors[0]["structured"] == "dict[state: str]"
    assert descriptors[0]["annotations"] == {"idempotentHint": True}
    assert descriptors[1]["structured"] is None
    assert descriptors[1]["annotations"] is None


@pytest.mark.asyncio
async def test_a_tool_list_row_is_every_tool_with_its_schema() -> None:
    """READ-SHOWS-001: a server's tool list is its own row."""

    remote_tools = [
        {
            "name": f"release_tool_{number}",
            "description": "Read one part of the release.",
            "inputSchema": {"type": "object"},
        }
        for number in range(9)
    ]
    context = MagicMock()
    context.sys_call = AsyncMock(
        side_effect=[{"session_id": "session-1"}, remote_tools]
    )
    tool = MCPTool()
    tool.setup(context)
    handle = await tool.connect("release")
    invoker = OutcomeRecordingToolInvoker()
    set_sandbox_ctx(context)
    set_tool_invoker(invoker)
    try:
        descriptors = await handle.list()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert isinstance(descriptors, list) and len(descriptors) == 9
    assert invoker.gists == [descriptors]


@pytest.mark.asyncio
async def test_the_server_inventory_row_is_every_server_descriptor() -> None:
    servers = [
        {
            "connect_id": f"server-{number}",
            "description": "A configured MCP server with a long description.",
            "origin": "ownerless",
            "plugin_name": None,
            "scope": "context",
            "status": "available",
        }
        for number in range(4)
    ]
    context = MagicMock()
    context.sys_call = AsyncMock(return_value=servers)
    tool = MCPListTool()
    tool.setup(context)

    assert tool.spec.gist is ToolGist.VALUE
    assert await tool() == servers


@pytest.mark.asyncio
async def test_explicit_repeated_calls_get_distinct_handle_identities() -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(
        side_effect=[
            {
                "call_id": "call-new-1",
                "operation_id": "operation-new-1",
                "tool": "release_status",
            },
            {
                "call_id": "call-new-2",
                "operation_id": "operation-new-2",
                "tool": "release_status",
            },
        ]
    )
    handle = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "release_status",
                "input_schema": {"type": "object"},
            }
        ],
    )
    set_sandbox_ctx(context)
    set_tool_invoker(direct_tool_invoker())
    try:
        first_result = await handle.call("release_status")
        second_result = await handle.call("release_status")
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert isinstance(first_result, MCPCallHandle)
    assert isinstance(second_result, MCPCallHandle)
    first = first_result
    second = second_result
    assert first.call_id == "call-new-1"
    assert first.call_id != second.call_id
    assert context.sys_call.await_count == 2


@pytest.mark.asyncio
async def test_call_handle_get_uses_stable_identity_after_reconnect() -> None:
    context = MagicMock()
    context.execution_mode = "agent_step"
    context.sys_call = AsyncMock(
        return_value={
            "kind": "succeeded",
            "result": {"value": [{"type": "text", "text": "ready"}]},
        }
    )
    original = MCPCallHandle(
        operation_id="operation-1",
        server_name="release",
        session_id="session-1",
        tool_name="release_status",
        call_id="call-1",
    )
    restored = MCPCallHandle.model_validate(original.model_dump())

    set_sandbox_ctx(context)
    set_tool_invoker(direct_tool_invoker())
    try:
        result = await restored.get()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert result == {"content": [{"type": "text", "text": "ready"}]}
    request = context.sys_call.await_args
    assert request is not None
    assert request.args[0] == "operation.result.read"
    request_payload = request.args[1]
    assert isinstance(request_payload, dict)
    assert request_payload["operation_id"] == "operation-1"
    # Agent-Step Handle reads wait at most five seconds on the Operation.
    assert request_payload["settle_seconds"] == 5.0


def test_forked_handle_preserves_session_identity_without_ephemeral_session() -> None:
    source = MCPHandle(server_name="release", session_id="session-1")
    source.mark_session_live()

    forked = MCPHandle.model_validate(source.model_dump())

    assert forked.identity_data() == source.identity_data()
    assert forked.session_live is False


@pytest.mark.asyncio
async def test_an_unheld_mcp_session_cannot_be_closed() -> None:
    driver = MCPDriver(implementations=_SESSION_MODULE.implementations())

    context: StepKernelCtx = MagicMock(spec=StepKernelCtx)
    context.run_id = "foreign-run"
    context.context_id = "context-1"
    with pytest.raises(RuntimeError):
        await _invoke_mcp(
            driver,
            "mcp.close",
            {"server_name": "release", "session_id": "session-1"},
            context,
        )


@pytest.mark.asyncio
async def test_forked_handle_reconnects_to_the_same_logical_mcp_session() -> None:
    source = MCPHandle(server_name="release", session_id="session-1")
    source.mark_session_live()
    forked = MCPHandle.model_validate(source.model_dump())
    context = MagicMock()
    context.sys_call = AsyncMock(
        return_value=[{"name": "release_status", "input_schema": {"type": "object"}}]
    )

    set_sandbox_ctx(context)
    set_tool_invoker(direct_tool_invoker())
    try:
        tools = await forked.list()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    request = context.sys_call.await_args
    assert request is not None
    assert request.args[0] == "mcp.list"
    payload = request.args[1]
    assert isinstance(payload, dict)
    assert payload["session_id"] == source.session_id
    assert payload["server_name"] == source.server_name
    assert forked.session_live is False
    assert isinstance(tools, list)
    assert len(tools) == 1
    descriptor = tools[0]
    assert isinstance(descriptor, dict)
    assert descriptor["name"] == "release_status"


@pytest.mark.asyncio
async def test_mcp_server_closes_exactly_once_after_the_final_reference() -> None:
    closed: list[MCPSessionId] = []

    async def _on_close(session_id: MCPSessionId) -> None:
        closed.append(session_id)

    worker: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await worker
    session = MCPSessionResource(
        asyncio.Queue(),
        worker,
        MCPSessionId("session-1"),
        MCPRuntimeServerConfig(
            name="release",
            transport=McpTransport.STDIO,
            command="python",
            connect_timeout_ms=1000,
        ),
        on_close=_on_close,
        queue_config=IngressQueueConfig(
            maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
        ),
    )

    await session.close()
    await session.close()

    assert closed == [MCPSessionId("session-1")]


@pytest.mark.asyncio
async def test_agent_close_releases_handle_at_public_boundary() -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(return_value=None)
    handle = MCPHandle(server_name="release", session_id="session-1")

    set_sandbox_ctx(context)
    set_tool_invoker(direct_tool_invoker())
    try:
        result = await handle.close()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert result == {"status": "closed"}
    assert handle.session is SessionState.CLOSED


class _RecordedHandleOperations:
    """Protocol stand-in for the Task-owned operation port.

    Only the durable Handle submissions and completions are retained; nothing
    about the driver's internal call order is observed.
    """

    def __init__(self) -> None:
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.started: list[OperationId] = []
        self.completions: list[HandleCompletion] = []
        self._changed = asyncio.Condition()

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        self.submissions[submission.operation_id] = submission

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        self.started.append(operation_id)

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        async with self._changed:
            self.completions.append(completion)
            self._changed.notify_all()

    async def wait_for_completions(self, count: int) -> None:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with self._changed:
                await self._changed.wait_for(lambda: len(self.completions) >= count)

    def handle_operation_record(self, operation_id: OperationId) -> None:
        del operation_id
        return None

    def handle_operation_records(self) -> tuple[()]:
        return ()


class _StalledMCPServer:
    """An MCP server that accepts a tool call and never answers it."""

    def __init__(self) -> None:
        self.tool_calls: list[str] = []
        self.called = asyncio.Event()
        self._never_answers = asyncio.Event()
        self._may_answer = False
        self.worker: asyncio.Task[object] | None = None

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> list[JsonObject]:
        return [
            {
                "name": MCP_TOOL_NAME,
                "description": "Read release status.",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"idempotentHint": True},
            }
        ]

    async def call_tool(
        self, tool_name: str, arguments: JsonObject
    ) -> ExternalToolCallResult:
        del arguments
        self.worker = asyncio.current_task()
        self.tool_calls.append(tool_name)
        self.called.set()
        await self._never_answers.wait()
        if not self._may_answer:
            raise AssertionError("the stalled MCP tool call must never answer")
        return ExternalToolCallResult(content=(), is_error=False)

    def release(self) -> None:
        """Let every call, queued ones included, answer from now on."""
        self._may_answer = True
        self._never_answers.set()


class _EnteredAsyncContext:
    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, *unused: object) -> bool:
        return False


class _PendingAtCrash(SimpleNamespace):
    server: _StalledMCPServer
    operations: _RecordedHandleOperations
    driver: MCPDriver
    context: StepKernelCtx
    session_id: str
    advertised_idempotent_hint: object
    pending_operation_id: str
    occupying_operation_id: str


@dataclass(frozen=True)
class _ScopedMcpConfiguration:
    values: dict[str, object]
    sources: tuple[PluginConfigValueSource, ...]

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        return dict(self.values)

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {}

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return self.sources


def _mcp_kernel_context(
    operations: _RecordedHandleOperations,
    private_root: Path,
) -> StepKernelCtx:
    values = {
        "servers": [
            {
                "name": MCP_SERVER_NAME,
                "command": "python",
                "args": ["-m", "release_server"],
                "env": {},
            }
        ]
    }
    sources = (
        PluginConfigValueSource(
            field_name="servers",
            entry_key=MCP_SERVER_NAME,
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=ContextRevision(
                context_id=ContextId("context-mcp-1"), revision=0
            ),
        ),
    )
    runtime_config = _ScopedMcpConfiguration(values, sources)
    context = MagicMock(
        run_id="run-mcp-1",
        context_id="context-mcp-1",
        instance_id="instance-mcp",
    )
    owner = ContextId(context.context_id)
    instance = InstanceId(context.instance_id)
    declaration = MCPServerConfig.model_validate(values["servers"][0])
    target = McpServerPermissionObject(
        instance_id=instance,
        owner=IMProfileOwner.context(owner),
        name=MCP_SERVER_NAME,
        endpoint_identity=prepare_mcp_stdio_endpoint(declaration),
    )
    record = ContextRecord(
        context_id=owner,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        goal="Exercise the held MCP server",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(
                rules=(
                    ObjectPermissionRule(
                        id="fixture-mcp",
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

    class _CurrentLineage:
        async def lineage(self, context_id):
            assert context_id == owner
            return ContextLineage(nodes=(record,))

    live = ContextLivePermissions(owner, _CurrentLineage())

    async def require_permissions(
        requirements, *, ownership=(), refusal_aliases=(), reason=None, disclosure=None
    ):
        decision = await live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)
        return granted(requirements)

    context.require_permissions = require_permissions
    context.live_permissions = live
    context.resolve_runtime_config = AsyncMock(return_value=runtime_config)
    context.resolve_package_mcp_servers = AsyncMock(return_value=())
    context.run_owned_operations = operations
    # A call left pending writes no file under this root; a real Path is
    # required because MCPDriver.write validates it before enqueueing the call.
    context.private_root = private_root
    return context


async def _crash_the_live_mcp_session(arranged: _PendingAtCrash) -> None:
    """Kill the session worker the way an abrupt runtime teardown would."""

    worker = arranged.server.worker
    assert worker is not None
    worker.cancel()
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await asyncio.gather(worker, return_exceptions=True)
    await arranged.operations.wait_for_completions(1)


async def _call_pending_at_crash_time(
    monkeypatch: pytest.MonkeyPatch,
) -> _PendingAtCrash:
    """Leave one MCP call unanswered at the moment the session dies.

    The first call occupies the server, so the second call is still owned by
    the runtime — never answered, never abandoned — when the crash lands.
    """

    server = _StalledMCPServer()
    monkeypatch.setattr(
        _SESSION_MODULE,
        "open_external_tool_session",
        lambda _config: _EnteredAsyncContext(server),
    )
    operations = _RecordedHandleOperations()
    context = _mcp_kernel_context(operations, Path(tempfile.gettempdir()))
    driver = MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=IngressQueueConfig(
            maxsize=64, backpressure_policy=QueueBackpressurePolicy.BLOCK
        ),
    )
    connected = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": MCP_SERVER_NAME}, context
    )
    session_id = str(connected["session_id"])

    descriptors = await _invoke_mcp(
        driver,
        "mcp.list",
        {"server_name": MCP_SERVER_NAME, "session_id": session_id},
        context,
    )
    assert isinstance(descriptors, list)
    annotations = TypeAdapter(list[JsonObject]).validate_python(descriptors)[0][
        "annotations"
    ]
    assert isinstance(annotations, dict)
    advertised = annotations.get("idempotentHint")

    occupying = await _invoke_mcp(
        driver,
        "mcp.call",
        {
            "server_name": MCP_SERVER_NAME,
            "session_id": session_id,
            "tool": MCP_TOOL_NAME,
            "arguments": {},
        },
        context,
    )
    occupying_operation_id = str(occupying["operation_id"])
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await server.called.wait()

    pending = await _invoke_mcp(
        driver,
        "mcp.call",
        {
            "server_name": MCP_SERVER_NAME,
            "session_id": session_id,
            "tool": MCP_TOOL_NAME,
            "arguments": {},
        },
        context,
    )
    return _PendingAtCrash(
        server=server,
        operations=operations,
        driver=driver,
        context=context,
        session_id=session_id,
        advertised_idempotent_hint=advertised,
        pending_operation_id=str(pending["operation_id"]),
        occupying_operation_id=occupying_operation_id,
    )


def _completion_status(
    arranged: _PendingAtCrash, operation_id: str
) -> OperationOutcome:
    (completion,) = (
        completion
        for completion in arranged.operations.completions
        if completion.operation_id == OperationId(operation_id)
    )
    assert isinstance(completion, HandleCompletionWithError)
    return completion.status


@pytest.mark.asyncio
async def test_a_queued_call_is_recorded_as_started_only_when_it_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arranged = await _call_pending_at_crash_time(monkeypatch)

    # Both calls are admitted and recorded, but only the one the session worker
    # took off the queue has left: the other has no started fact yet.
    assert set(arranged.operations.submissions) == {
        OperationId(arranged.occupying_operation_id),
        OperationId(arranged.pending_operation_id),
    }
    assert all(
        submission.defer_start
        for submission in arranged.operations.submissions.values()
    )
    assert arranged.operations.started == [OperationId(arranged.occupying_operation_id)]
    assert arranged.server.tool_calls == [MCP_TOOL_NAME]


@pytest.mark.asyncio
async def test_a_session_lost_with_a_queued_call_settles_the_unsent_call_as_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arranged = await _call_pending_at_crash_time(monkeypatch)

    await _crash_the_live_mcp_session(arranged)

    # The queued call provably never ran; the sent one has no completion here
    # because its request was in flight when the worker died, and its Operation
    # stays executing, which a restart reads as outcome_unknown.
    assert (
        _completion_status(arranged, arranged.pending_operation_id)
        is OperationOutcome.FAILED
    )
    assert arranged.operations.started == [OperationId(arranged.occupying_operation_id)]
    assert arranged.server.tool_calls == [MCP_TOOL_NAME]


@pytest.mark.asyncio
async def test_pending_at_crash_call_is_never_repeated_for_an_idempotent_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arranged = await _call_pending_at_crash_time(monkeypatch)
    assert arranged.advertised_idempotent_hint is True
    assert arranged.server.tool_calls == [MCP_TOOL_NAME]

    await _crash_the_live_mcp_session(arranged)
    reconnected = await _invoke_mcp(
        arranged.driver,
        "mcp.connect",
        {"connect_id": MCP_SERVER_NAME},
        arranged.context,
    )
    with pytest.raises(MCPSessionClosed):
        await _invoke_mcp(
            arranged.driver,
            "mcp.list",
            {"server_name": MCP_SERVER_NAME, "session_id": arranged.session_id},
            arranged.context,
        )

    assert reconnected["session_id"] == arranged.session_id
    assert arranged.server.tool_calls == [MCP_TOOL_NAME]
    statuses = [
        completion.status
        for completion in arranged.operations.completions
        if completion.operation_id == OperationId(arranged.pending_operation_id)
    ]
    assert statuses == [OperationOutcome.FAILED]


class _CountingInvoker:
    """A tool invoker that records how many calls actually reached it."""

    def __init__(self) -> None:
        self.reached = 0
        self._delegate = direct_tool_invoker()

    async def __call__(
        self,
        ctx: ISandboxCtx,
        *,
        tool_name: str,
        signature: str,
        description: str,
        contract_payload: dict[str, str],
        fn: Callable[..., object],
        call_args: tuple[object, ...],
        call_kwargs: dict[str, object],
        doc_name: str | None = None,
    ) -> object:
        self.reached += 1
        return await self._delegate(
            ctx,
            tool_name=tool_name,
            signature=signature,
            description=description,
            contract_payload=contract_payload,
            fn=fn,
            call_args=call_args,
            doc_name=doc_name,
            call_kwargs=call_kwargs,
        )


@pytest.mark.asyncio
async def test_an_unawaited_handle_method_call_names_the_await_it_needs() -> None:
    context = MagicMock()
    context.sys_call = AsyncMock(
        return_value={
            "call_id": "call-new-1",
            "operation_id": "operation-new-1",
            "tool": "release_status",
        }
    )
    handle = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[{"name": "release_status", "input_schema": {"type": "object"}}],
    )
    invoker = _CountingInvoker()
    set_sandbox_ctx(context)
    set_tool_invoker(invoker)
    try:
        pending = handle.call("release_status")
        with pytest.raises(TypeError) as refused:
            pending.get()
        never_started = (invoker.reached, context.sys_call.await_count)
        awaited = await handle.call("release_status")
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)

    assert str(refused.value) == (
        "<MCPHandle>.call(...) is async: write 'await <MCPHandle>.call(...)'"
    )
    assert never_started == (0, 0)
    assert isinstance(awaited, MCPCallHandle)
    assert invoker.reached == 1
    pending.__await__().close()


def test_a_handle_method_called_outside_a_sandbox_context_is_a_coroutine() -> None:
    handle = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[{"name": "release_status", "input_schema": {"type": "object"}}],
    )

    outside = handle.call("release_status")

    assert asyncio.iscoroutine(outside)
    outside.close()


_SHORTENED_SECONDS = 0.05


@pytest.mark.asyncio
async def test_calls_a_server_never_answers_time_out_and_the_session_still_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the call the server holds and the one queued behind it end."""

    monkeypatch.setattr(mcp_driver, "MCP_CALL_TIMEOUT_SECONDS", _SHORTENED_SECONDS)
    arranged = await _call_pending_at_crash_time(monkeypatch)

    await arranged.operations.wait_for_completions(2)
    still_listed = await _invoke_mcp(
        arranged.driver,
        "mcp.list",
        {"server_name": MCP_SERVER_NAME, "session_id": arranged.session_id},
        arranged.context,
    )

    completions = arranged.operations.completions
    assert {completion.operation_id for completion in completions} == set(
        arranged.operations.submissions
    )
    assert [completion.status for completion in completions] == [
        OperationOutcome.TIMED_OUT,
        OperationOutcome.TIMED_OUT,
    ]
    errors = [
        completion.error
        for completion in completions
        if isinstance(completion, HandleCompletionWithError)
    ]
    assert [(error.category.value, str(error.code)) for error in errors] == [
        ("timeout", "mcp_call_timed_out"),
        ("timeout", "mcp_call_timed_out"),
    ]
    assert isinstance(still_listed, list)
    assert [row["name"] for row in still_listed] == [MCP_TOOL_NAME]


class _ListStallsOnceMCPServer:
    """An MCP server that never answers its first tool listing."""

    def __init__(self, answer: ExternalToolCallResult) -> None:
        self._answer = answer
        self._listings = 0
        self._never_answers = asyncio.Event()

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> list[JsonObject]:
        self._listings += 1
        if self._listings == 1:
            await self._never_answers.wait()
        return [
            {
                "name": MCP_TOOL_NAME,
                "description": "Read release status.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    async def call_tool(
        self, tool_name: str, arguments: JsonObject
    ) -> ExternalToolCallResult:
        del tool_name, arguments
        return self._answer


@pytest.mark.asyncio
async def test_a_listing_a_server_never_answers_does_not_hold_the_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    server = _ListStallsOnceMCPServer(
        ExternalToolCallResult(
            content=({"type": "text", "text": "released"},),
            structured_content=None,
            is_error=False,
        )
    )
    monkeypatch.setattr(
        _SESSION_MODULE,
        "open_external_tool_session",
        lambda _config: _EnteredAsyncContext(server),
    )
    operations = _RecordedHandleOperations()
    context = _mcp_kernel_context(operations, tmp_path)
    driver = MCPDriver(implementations=_SESSION_MODULE.implementations())
    connected = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": MCP_SERVER_NAME}, context
    )
    session_id = str(connected["session_id"])
    list_payload: dict[str, object] = {
        "server_name": MCP_SERVER_NAME,
        "session_id": session_id,
    }

    with pytest.raises(TimeoutError):
        await _invoke_mcp(driver, "mcp.list", list_payload, context)
    await _invoke_mcp(
        driver,
        "mcp.call",
        {**list_payload, "tool": MCP_TOOL_NAME, "arguments": {}},
        context,
    )
    await operations.wait_for_completions(1)

    assert [completion.status for completion in operations.completions] == [
        OperationOutcome.SUCCEEDED
    ]


class _AnsweringMCPServer:
    """An MCP server whose one tool answers with a fixed CallToolResult."""

    def __init__(self, answer: ExternalToolCallResult) -> None:
        self._answer = answer

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> list[JsonObject]:
        return [
            {
                "name": MCP_TOOL_NAME,
                "description": "Read release status.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    async def call_tool(
        self, tool_name: str, arguments: JsonObject
    ) -> ExternalToolCallResult:
        del tool_name, arguments
        return self._answer


async def _settled_call(
    monkeypatch: pytest.MonkeyPatch,
    private_root: Path,
    answer: ExternalToolCallResult,
) -> HandleCompletion:
    """Connect, list, and call through the driver; return the recorded completion."""

    server = _AnsweringMCPServer(answer)
    monkeypatch.setattr(
        _SESSION_MODULE,
        "open_external_tool_session",
        lambda _config: _EnteredAsyncContext(server),
    )
    operations = _RecordedHandleOperations()
    context = _mcp_kernel_context(operations, private_root)
    driver = MCPDriver(implementations=_SESSION_MODULE.implementations())
    connected = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": MCP_SERVER_NAME}, context
    )
    session_id = str(connected["session_id"])
    await _invoke_mcp(
        driver,
        "mcp.list",
        {"server_name": MCP_SERVER_NAME, "session_id": session_id},
        context,
    )
    await _invoke_mcp(
        driver,
        "mcp.call",
        {
            "server_name": MCP_SERVER_NAME,
            "session_id": session_id,
            "tool": MCP_TOOL_NAME,
            "arguments": {},
        },
        context,
    )
    await operations.wait_for_completions(1)
    await _invoke_mcp(
        driver,
        "mcp.close",
        {"server_name": "release", "session_id": session_id},
        context,
    )
    (completion,) = operations.completions
    return completion


async def _get_through_the_driver(
    monkeypatch: pytest.MonkeyPatch,
    private_root: Path,
    answer: ExternalToolCallResult,
    *,
    invoker: ToolInvoker | None = None,
) -> object:
    """What MCPCallHandle.get() returns for one real driver call."""

    completion = await _settled_call(monkeypatch, private_root, answer)
    assert isinstance(completion, HandleCompletionWithResult)
    context = MagicMock()
    context.execution_mode = "agent_step"
    context.sys_call = AsyncMock(
        return_value={
            "kind": "succeeded",
            "result": completion.result.model_dump(mode="json"),
        }
    )
    call_handle = MCPCallHandle(
        operation_id=str(completion.operation_id),
        server_name=MCP_SERVER_NAME,
        session_id="session-1",
        tool_name=MCP_TOOL_NAME,
        call_id="call-1",
    )
    set_sandbox_ctx(context)
    set_tool_invoker(invoker or direct_tool_invoker())
    try:
        return await call_handle.get()
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)


def _text(text: str) -> JsonObject:
    return {"type": "text", "text": text}


@pytest.mark.asyncio
async def test_a_large_call_result_row_is_the_blocks_the_call_returned(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """READ-SHOWS-001, READ-SHOWS-003: MCPCallHandle.get's row is its content blocks."""

    report = "".join(f"release {number}: shipped\n" for number in range(120))
    invoker = OutcomeRecordingToolInvoker()

    result = await _get_through_the_driver(
        monkeypatch,
        tmp_path,
        ExternalToolCallResult(
            content=(_text(report),),
            is_error=False,
            structured_content={"releases": 120},
        ),
        invoker=invoker,
    )

    expected = {
        "content": [
            {"type": "structured", "structured": {"releases": 120}},
            {"type": "text", "text": report},
        ]
    }
    assert result == expected
    assert invoker.gists == [expected]
    assert MCPCallHandle.result_gist(result) == result, (
        "a delivered readiness states the same result"
    )


@pytest.mark.asyncio
async def test_a_small_call_result_is_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    invoker = OutcomeRecordingToolInvoker()

    blocks = await _get_through_the_driver(
        monkeypatch,
        tmp_path,
        ExternalToolCallResult(content=(_text("Notification sent"),), is_error=False),
        invoker=invoker,
    )

    assert invoker.gists == [blocks]


@pytest.mark.parametrize(
    ("answer", "blocks"),
    [
        pytest.param(
            ExternalToolCallResult(
                content=(_text('{"flight": "CA1234", "status": "On Time"}'),),
                is_error=False,
            ),
            [
                {
                    "type": "structured",
                    "structured": {"flight": "CA1234", "status": "On Time"},
                }
            ],
            id="json-text-only",
        ),
        pytest.param(
            ExternalToolCallResult(
                content=(_text('{"ok": true, "n": 2}'),),
                is_error=False,
                structured_content={"ok": True, "n": 2},
            ),
            [{"type": "structured", "structured": {"ok": True, "n": 2}}],
            id="structured-content-with-identical-text",
        ),
        pytest.param(
            ExternalToolCallResult(
                content=(_text("Found 2 items."),),
                is_error=False,
                structured_content={"items": [1, 2]},
            ),
            [
                {"type": "structured", "structured": {"items": [1, 2]}},
                {"type": "text", "text": "Found 2 items."},
            ],
            id="structured-content-with-different-text",
        ),
        pytest.param(
            ExternalToolCallResult(
                content=(_text("Notification sent"),), is_error=False
            ),
            [{"type": "text", "text": "Notification sent"}],
            id="plain-text",
        ),
        pytest.param(
            ExternalToolCallResult(content=(_text("42"),), is_error=False),
            [{"type": "text", "text": "42"}],
            id="json-scalar-text",
        ),
        pytest.param(
            ExternalToolCallResult(
                content=(_text('[{"id": 1}, {"id": 2}]'),), is_error=False
            ),
            [{"type": "structured", "structured": [{"id": 1}, {"id": 2}]}],
            id="json-array-text",
        ),
    ],
)
@pytest.mark.asyncio
async def test_get_returns_the_content_blocks_with_structured_data_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: ExternalToolCallResult,
    blocks: list[JsonObject],
) -> None:
    """MCP-BLOCKS-001/002: one list, one structured block first, no repeat."""

    result = await _get_through_the_driver(monkeypatch, tmp_path, answer)

    assert result == {"content": blocks}


@pytest.mark.asyncio
async def test_a_blob_is_a_resource_link_to_a_private_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MCP-BLOCKS-003: the bytes are a file; the block names it."""

    image_bytes = b"fake-png-bytes"
    answer = ExternalToolCallResult(
        content=(
            {
                "type": "image",
                "mimeType": "image/png",
                "data": base64.b64encode(image_bytes).decode(),
            },
        ),
        is_error=False,
    )

    result = await _get_through_the_driver(monkeypatch, tmp_path, answer)

    assert isinstance(result, dict)
    content = result["content"]
    assert isinstance(content, list)
    (block,) = content
    assert isinstance(block, dict)
    assert set(block) == {"type", "uri", "name"}
    assert block["type"] == "resource_link"
    materialized = Path(str(block["uri"]))
    assert materialized.parent == (tmp_path / "mcp" / MCP_SERVER_NAME).resolve()
    assert materialized.read_bytes() == image_bytes
    assert block["name"] == materialized.name


@pytest.mark.asyncio
async def test_a_tool_error_is_raised_not_returned(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MCP-BLOCKS-004: isError true fails the call with what the tool reported."""

    answer = ExternalToolCallResult(
        content=(_text('{"error": "Cache Unavailable"}'),),
        is_error=True,
    )

    completion = await _settled_call(monkeypatch, tmp_path, answer)

    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.FAILED
    assert completion.error.agent_sentence == (
        f"{MCP_TOOL_NAME} returned an error: Cache Unavailable"
    )


@pytest.mark.asyncio
async def test_a_queued_call_is_recorded_as_started_when_the_session_reaches_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arranged = await _call_pending_at_crash_time(monkeypatch)
    assert arranged.operations.started == [OperationId(arranged.occupying_operation_id)]

    arranged.server.release()
    await arranged.operations.wait_for_completions(2)

    assert arranged.operations.started == [
        OperationId(arranged.occupying_operation_id),
        OperationId(arranged.pending_operation_id),
    ]
    assert arranged.server.tool_calls == [MCP_TOOL_NAME, MCP_TOOL_NAME]
    assert {completion.status for completion in arranged.operations.completions} == {
        OperationOutcome.SUCCEEDED
    }
