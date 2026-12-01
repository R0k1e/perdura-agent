"""A Handle completion that cannot commit settles its Operation as failed.

A real Task starts a Shell command, or an MCP tool call, and parks on its
Handle. The driver's completion is made to raise before it commits anything,
which is what a refused result or a defect in the completion does. The
Operation must still reach a terminal state, so the Task is woken by the
ordinary readiness and ``get()`` raises, instead of the Handle staying
pending for ever.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import wait_for_context_completion
from helpers.held_loop_clock import held_loop_clock
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import FILE_NOTIFICATION_BACKSTOP_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    patch_context_permission_rules,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.runtime_settings import (
    MCPServerConfig as NativeMCPServerConfig,
)
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
    OwnerScopeKind,
    PermissionLevel,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from returns.result import Success

pytestmark = [
    pytest.mark.xdist_group("completion-cannot-commit"),
    pytest.mark.contract_family("runtime.storage"),
]

_CAUSE = "the completion raised before it committed"
_UNSETTLED_RUN_SECONDS = FILE_NOTIFICATION_BACKSTOP_SECONDS

_SPAWN_PROGRAM = execute_python_turn(
    "Start a quick command and park on it.",
    """session = await shell.new_session()
quick_job = await session.spawn(["bash", "-c", "printf done"])
await suspend()""",
)

_READ_PROGRAM = execute_python_turn(
    "The command settled; read how.",
    """try:
    await quick_job.get()
    observation_report = {"raised": None}
except Exception as exc:
    observation_report = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": str(exc.error.category.value),
        "details": exc.error.details,
        "summary": exc.error.developer.summary,
        "operation_id": str(quick_job.operation_id),
    }
await session.close()
"""
    + written_report_return("observation_report"),
)


@pytest.mark.anyio
async def test_a_completion_that_raises_settles_its_operation_failed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injected = 0

    complete = RunOwnedOperationExecutor.complete_handle_operation

    async def raise_before_committing(self, completion) -> None:
        nonlocal injected
        if (
            completion.operation == "shell.invocation"
            and completion.status is OperationOutcome.SUCCEEDED
        ):
            injected += 1
            raise RuntimeError(_CAUSE)
        await complete(self, completion)

    monkeypatch.setattr(
        RunOwnedOperationExecutor, "complete_handle_operation", raise_before_committing
    )
    store_root = module_temp_root / "completion-cannot-commit" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SPAWN_PROGRAM, _READ_PROGRAM),
    ) as (client, _inference):
        # An unsettled Operation leaves the Context waiting for its readiness.
        with anyio.fail_after(FILE_NOTIFICATION_BACKSTOP_SECONDS):
            run = await execute_agent_program(
                client,
                "park on a quick command",
                permissions=owned_context_permissions(),
            )
        report = await read_written_json_object(
            store_root, run.context_id, context="completion that cannot commit"
        )
        steps = await read_test_context_steps(store_root, run.context_id)
        woken_step = await read_test_run_step_context(
            store_root, run.context_id, steps[1].run_id, steps[1].step_id
        )

        assert injected == 1
        assert report["raised"] == "OperationFailed"
        assert report["code"] == "handle_completion_failed"
        assert report["category"] == "internal"
        assert report["details"] == {"exception_type": "RuntimeError"}

        assert woken_step.mailbox_items is not None
        (readiness,) = (
            item.message.data
            for item in woken_step.mailbox_items
            if str(item.message.meta.name) == "handle.ready"
            and item.message.data["operation_id"] == report["operation_id"]
        )
        assert readiness["status"] == "failed"


_MCP_SERVER = (
    Path(__file__).resolve().parents[2] / "fixtures" / "stalling_mcp_server.py"
)
_MCP_SERVER_NAME = "answering"

_CALL_PROGRAM = execute_python_turn(
    "Call a tool that answers at once and park on the call.",
    f"""server = await mcp.connect({_MCP_SERVER_NAME!r})
answered_call = await server.call("echo", message="answered")
await suspend()""",
)

_READ_CALL_PROGRAM = execute_python_turn(
    "The call settled; read how.",
    """try:
    await answered_call.get()
    observation_report = {"raised": None}
except Exception as exc:
    observation_report = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": str(exc.error.category.value),
        "details": exc.error.details,
        "summary": exc.error.developer.summary,
        "operation_id": str(answered_call.operation_id),
    }
"""
    + written_report_return("observation_report"),
)


def _configured_stdio_server() -> MCPServerConfig:
    """The server this scenario declares, and the only one it may allow."""
    return MCPServerConfig(
        name=_MCP_SERVER_NAME,
        transport=McpTransport.STDIO,
        command=sys.executable,
        args=[str(_MCP_SERVER)],
    )


def _configured_mcp_server_rule(
    context_id: str, declaration: MCPServerConfig
) -> ObjectPermissionRuleDraft:
    """Read-write on the declared server at the endpoint the Host prepares.

    ``prepare_mcp_stdio_endpoint`` is the identity ``mcp.connect`` and
    ``MCPHandle.call`` require. A stdio declaration allocates no network
    endpoint and names no secret, so those requirements stay empty. The
    owner is the Context that declared this server.
    """
    endpoint_identity = prepare_mcp_stdio_endpoint(
        NativeMCPServerConfig.model_validate(declaration.model_dump(mode="json"))
    )
    return ObjectPermissionRuleDraft(
        object=McpServerPermissionObject(
            instance_id=str(LOCAL_INSTANCE_ID),
            owner=IMProfileOwner(
                scope=OwnerScopeKind.CONTEXT,
                owner_id=context_id,
            ),
            name=declaration.name,
            endpoint_identity=endpoint_identity,
        ),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.TASK,
    )


@asynccontextmanager
async def _mcp_completion_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[Client, httpx.AsyncClient, QueuedInferenceServer]]:
    """Open the public Host with an operator client that can name the server."""
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            (_CALL_PROGRAM, _READ_CALL_PROGRAM),
        ) as inference,
        AsyncExitStack() as resources,
    ):
        app = create_test_http_app(store_root)
        await resources.enter_async_context(app.router.lifespan_context(app))
        transport = httpx.ASGITransport(app=app)
        token = http_app_token(app)
        client = await resources.enter_async_context(
            Client.connect("http://perdura.test", transport=transport, token=token)
        )
        operator = await resources.enter_async_context(
            httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=transport,
                headers={"Authorization": f"Bearer {token}"},
            )
        )
        yield client, operator, inference


@pytest.mark.anyio
async def test_an_mcp_call_completion_that_raises_settles_its_operation_failed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    injected = 0

    complete = RunOwnedOperationExecutor.complete_handle_operation

    async def raise_before_committing(self, completion) -> None:
        nonlocal injected
        if (
            completion.operation == "mcp.call"
            and completion.status is OperationOutcome.SUCCEEDED
        ):
            injected += 1
            raise RuntimeError(_CAUSE)
        await complete(self, completion)

    driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver
    call = driver.mcp_call

    async def admit_after_clock_advance(self, intent, ctx):
        with held_loop_clock() as clock:
            admitted = await call(self, intent, ctx)
            clock.advance(2.0)
            for _ in range(4):
                await asyncio.sleep(0)
            return admitted

    monkeypatch.setattr(
        RunOwnedOperationExecutor, "complete_handle_operation", raise_before_committing
    )
    monkeypatch.setattr(driver, "mcp_call", admit_after_clock_advance)
    declaration = _configured_stdio_server()
    store_root = module_temp_root / "mcp-completion-cannot-commit" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with _mcp_completion_host(store_root, monkeypatch) as (
        client,
        operator,
        inference,
    ):
        # The grant has to land before the first step asks to connect.
        inference.hold_first_response()
        try:
            created = await client.contexts.create(
                ContextCreateRequest(
                    goal="park on an MCP call",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[declaration],
                    ),
                ),
                idempotency_key=IdempotencyKey("run:mcp-completion-cannot-commit"),
            )
            assert isinstance(created, Success), created
            context = created.unwrap()
            await patch_context_permission_rules(
                operator,
                str(context.context_id),
                PermissionRulesDraft(
                    rules=[
                        _configured_mcp_server_rule(
                            str(context.context_id), declaration
                        )
                    ]
                ),
                idempotency_key=f"mcp-completion-authority:{context.context_id}",
            )
        finally:
            inference.release_first_response()
        # An unsettled Operation leaves the Context waiting for its readiness.
        with anyio.fail_after(_UNSETTLED_RUN_SECONDS):
            result = await wait_for_context_completion(
                client, SdkContextId(context.context_id)
            )
        assert isinstance(result, Success), result
        run = result.unwrap()
        assert run.status is ContextGoalStatus.RETURNED, run
        report = await read_written_json_object(
            store_root, run.context_id, context="MCP completion cannot commit"
        )
        steps = await read_test_context_steps(store_root, run.context_id)
        woken_step = await read_test_run_step_context(
            store_root, run.context_id, steps[1].run_id, steps[1].step_id
        )

        assert injected == 1
        assert report["raised"] == "OperationFailed"
        assert report["code"] == "handle_completion_failed"
        assert report["category"] == "internal"
        assert report["details"] == {"exception_type": "RuntimeError"}

        assert woken_step.mailbox_items is not None
        (readiness,) = (
            item.message.data
            for item in woken_step.mailbox_items
            if str(item.message.meta.name) == "handle.ready"
            and item.message.data["operation_id"] == report["operation_id"]
        )
        assert readiness["status"] == "failed"
