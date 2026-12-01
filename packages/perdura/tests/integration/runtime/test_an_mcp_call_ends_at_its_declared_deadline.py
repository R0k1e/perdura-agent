"""An MCP tool call its server does not answer ends when its time is up.

The server here is a real stdio MCP server whose ``stall`` tool answers only
after a time far longer than the call is given, and whose ``echo`` tool answers
at once. The call's time is the driver's one declared figure, shortened for
this scenario so nothing waits five minutes.

Driven through a real Agent run that parks on the stalled call, so what is
asserted is what the Agent was given: the readiness that woke it, what
``get()`` raised, and what a later call on the same connection returned.
"""

from __future__ import annotations

import sys
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import (
    CLOSE_GROUNDED_WORK_PROGRAM,
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    json_object,
    patch_context_permission_rules,
)
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig as NativeMCPServerConfig
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
    OwnerScopeKind,
    PermissionLevel,
)
from perdura.sdk import ContextId as RemoteContextId
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.mcp")

_STALLING_SERVER = (
    Path(__file__).resolve().parents[2] / "fixtures" / "stalling_mcp_server.py"
)
_SERVER_NAME = "stalling"
_DECLARED_SECONDS = 2.0
# The fixture never answers the stalled call. The test supplies the deadline.
_ECHOED = "after the stalled call"
_WOKEN_STEP = GROUNDED_WORK_PRELUDE_STEPS + 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds a call to the prepared test MCP server and suspends on its handle; interpolated server name and delay are fixture data, not installation source.",
)
def _build_start_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Start a call the server will not answer in time and park on it.",
        f"""server = await mcp.connect({_SERVER_NAME!r})
stalled = await server.call("stall")
await scenario_work.wait(stalled)
await suspend()""",
    )


_START_PROGRAM = _build_start_program()

_READ_PROGRAM = execute_python_turn(
    "Read the call the readiness announced, then call the server again.",
    f"""try:
    await stalled.get()
    outcome = {{"raised": None, "category": None, "code": None}}
except Exception as exc:
    error = getattr(exc, "error", None)
    outcome = {{
        "raised": type(exc).__name__,
        "category": None if error is None else str(error.category.value),
        "code": None if error is None else str(error.code),
    }}
later = await server.call("echo", message={_ECHOED!r})
deadline_report = {{
    "operation_id": str(stalled.operation_id),
    "outcome": outcome,
    "later_call": await later.get(),
}}""",
)

_REPORT_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """return deadline_report""",
)


@pytest.mark.anyio
async def test_a_stalled_mcp_call_times_out_and_its_session_takes_the_next_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        builtin_plugin_module("tool-mcp", "driver"),
        "MCP_CALL_TIMEOUT_SECONDS",
        _DECLARED_SECONDS,
    )
    store_root = tmp_path / "instance"
    declaration = MCPServerConfig(
        name=_SERVER_NAME,
        transport=McpTransport.STDIO,
        command=sys.executable,
        args=[str(_STALLING_SERVER)],
    )
    endpoint = prepare_mcp_stdio_endpoint(
        NativeMCPServerConfig.model_validate(declaration.model_dump(mode="json"))
    )
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            grounded_programs(
                _START_PROGRAM,
                _READ_PROGRAM,
                CLOSE_GROUNDED_WORK_PROGRAM,
                _REPORT_PROGRAM,
            ),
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
        inference.hold_first_response()
        try:
            result = await client.contexts.create(
                ContextCreateRequest(
                    goal="call an MCP tool whose server does not answer in time",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[declaration],
                    ),
                ),
                idempotency_key=IdempotencyKey("run:mcp-call-deadline"),
            )
            assert isinstance(result, Success), result
            created = result.unwrap()
            await patch_context_permission_rules(
                operator,
                str(created.context_id),
                PermissionRulesDraft(
                    rules=[
                        ObjectPermissionRuleDraft(
                            object=McpServerPermissionObject(
                                instance_id=str(LOCAL_INSTANCE_ID),
                                owner=IMProfileOwner(
                                    scope=OwnerScopeKind.CONTEXT,
                                    owner_id=str(created.context_id),
                                ),
                                name=_SERVER_NAME,
                                endpoint_identity=endpoint,
                            ),
                            level=PermissionLevel.READ_WRITE,
                            lifetime=PermissionRuleLifetime.TASK,
                        )
                    ]
                ),
                idempotency_key=f"mcp-deadline-authority:{created.context_id}",
            )
        finally:
            inference.release_first_response()
        assert isinstance(result, Success), result
        result = await wait_for_context_completion(
            client, RemoteContextId(result.unwrap().context_id)
        )
        assert isinstance(result, Success), result
        run = result.unwrap()
        assert run.status is ContextGoalStatus.RETURNED, run
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        woken = await read_test_run_step_context(
            store_root,
            ContextId(run.context_id),
            steps[_WOKEN_STEP].run_id,
            steps[_WOKEN_STEP].step_id,
        )

        report = json_object(run.output, context="MCP call deadline run output")
        (readiness,) = [
            item.message.data
            for item in woken.mailbox_items or ()
            if str(item.message.meta.name) == "handle.ready"
            and isinstance(item.message.data, dict)
            and item.message.data["operation_id"] == report["operation_id"]
        ]

        assert readiness["status"] == "timed_out"
        assert report["outcome"] == {
            "raised": "OperationTimedOut",
            "category": "timeout",
            "code": "mcp_call_timed_out",
        }
        later_call = report["later_call"]
        assert isinstance(later_call, dict)
        content = later_call["content"]
        assert isinstance(content, list)
        assert {"type": "text", "text": _ECHOED} in content
