"""A child Run speaks through its Context's canonical parent Channel.

The native ownership boundary is a child Context with its own operator
Channel, plus a parent Channel addressed by the child's ``me.parent``. The
child Run can speak first; its message remains on that Channel and does not
appear in its Context's operator Channel.
"""

from __future__ import annotations

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.api.http.deps import HostServerState
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

_PARENT_START = execute_python_turn(
    "Starting a child Run on its Context parent Channel.",
    """child = await agents.create("Send one message through me.parent and return its canonical identities.", returns=dict)
parent_channel_report = {
    "parent_context_id": str(me.context.context_id),
    "child_context_id": str(child.context_id),
}
"""
    + written_report_return("parent_channel_report"),
)

_CHILD_SEND = execute_python_turn(
    "Sending on the canonical Context parent Channel.",
    """if me.parent is None:
    raise RuntimeError("The child Context must have its parent Channel.")

message_text = "hello from the child Context"
sent = await me.parent.send(message_text)
parent_page = await me.parent.messages()
operator_page = await me.dashboard.messages()
child_report = {
    "handle_type": type(me.parent).__name__,
    "channel_id": me.parent.channel_id,
    "owner_context_id": str(me.parent.owner_context_id),
    "message_id": sent.message_id,
    "parent_messages": [row["data"]["text"] for row in parent_page["messages"]],
    "operator_channel_id": me.dashboard.channel_id,
    "operator_messages": [row["data"]["text"] for row in operator_page["messages"]],
}
return child_report""",
)


async def _run_to_completion(
    client: Client,
    state: HostServerState,
    *,
    task: str,
    idempotency_key: str,
):
    started_result = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    result = await wait_for_context_completion(client, SDKContextId(started.context_id))
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.anyio
async def test_child_run_speaks_on_its_parent_channel_without_operator_leak(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "parent-channel"
    # Neither Run opens a WorkItem or registers a wait, so each takes its one
    # Step without a prelude.
    responses = (
        _PARENT_START,
        _CHILD_SEND,
        execute_python_turn("Ending after the child message.", "return"),
    )
    async with scripted_inference(store_root, monkeypatch, responses):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                parent_run = await _run_to_completion(
                    client,
                    state,
                    task="send a child Run message on its canonical parent Channel",
                    idempotency_key="run:child-run-parent-channel",
                )
                assert parent_run.execution_status is ContextExecutionStatus.IDLE, (
                    parent_run.execution_error
                )
                parent_report = await read_written_json_object(
                    store_root,
                    ContextId(parent_run.context_id),
                    context="child parent-channel run output",
                )
                parent_context_id = ContextId(parent_report["parent_context_id"])
                child_context_id = ContextId(parent_report["child_context_id"])
                child_result = await wait_for_context_completion(
                    client, SDKContextId(str(child_context_id))
                )
                assert isinstance(child_result, Success), child_result
                child = child_result.unwrap()

    assert child.execution_status is ContextExecutionStatus.IDLE, child.execution_error
    assert isinstance(child.output, dict)
    assert child.output["handle_type"] == "ChannelHandle"
    assert child.output["channel_id"] == str(
        parent_context_channel_id(child_context_id, parent_context_id)
    )
    assert child.output["owner_context_id"] == str(child_context_id)
    assert child.output["message_id"]
    assert child.output["parent_messages"] == ["hello from the child Context"]
    assert child.output["operator_channel_id"] != child.output["channel_id"]


pytestmark = pytest.mark.contract_family("runtime.messaging")
