"""An unavailable bot-first capability explains the pending connection's next action."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.conversation_runs import post_directed_message
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.im_activation import (
    SCAN_TURN,
    SCANNER_OPEN_ID,
    SETTLED_MARKER,
    SPARE_SETUP_TURN,
    ActivationInference,
    FeishuDouble,
    install_feishu_doubles,
    marked,
    write_activation_report,
)
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
    wait_for_delivery_inputs,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.gateway import IMChatType, IMDirectConversation, IMEvent
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.gateway")

_ACTION_MARKER = "im-required-action.json"

_ACTIVATE = execute_python_turn(
    "Activate the verified setup person and wait for its actual outcome.",
    """trace.append(["setup", (await settled)["status"]])
profile = next(p for p in await comms.list_configured() if p.name == "work")
activation = profile.activate_for_context(greeting="会话已就绪。")
await suspend()
""",
)

_READ_ACTION = execute_python_turn(
    "Read the necessary user action while the activation is still pending.",
    f"""import json
from pathlib import Path
notice = next(message.gist for message in me.mailbox[me.step] if message.meta["name"] == "communication.delivery_abandoned")
try:
    await activation
except Exception:
    still_pending = True
else:
    raise AssertionError("A required first message cannot be a terminal activation")
action_report = {{
    "action": notice["activation"],
    "still_pending": still_pending,
    "ready_notices": sum(message.meta["name"] == "handle.ready" for message in me.mailbox[me.step]),
}}
(Path(me.agentdir) / "{_ACTION_MARKER}").write_text(json.dumps(action_report), encoding="utf-8")
await suspend()
""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds a fixed activation observation and JSON report; no caller program, installation or launch configuration is accepted.",
)
def _connected_report_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Read the same activation after the person's first message.",
        """outcome = await activation
assert await activation == outcome
await item.complete()
report = {"status": outcome["status"], "session": outcome["attached_session_id"], "verified": outcome["verification_delivered"]}
"""
        + write_activation_report(),
    )


_READ_CONNECTED = _connected_report_program()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Joins this module's fixed Feishu setup and scan scripts into one native turn; no process or installer is generated.",
)
def _native_turn(summary: str, *codes: str) -> ExecutePythonTurn:
    return execute_python_turn(summary, "".join(codes))


async def _unsupported_first_send(
    self: FeishuDouble, person: str, text: str, *, idempotency_key: str = ""
) -> IMDirectConversation | None:
    self.greeted.append(person)
    self.greeting_texts.append(text)
    self.send_entered.set()
    return None


@pytest.mark.anyio
async def test_an_unsupported_bot_first_send_explains_its_pending_user_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned = threading.Event()
    doubles = install_feishu_doubles(monkeypatch, scanned)
    monkeypatch.setattr(FeishuDouble, "greet_setup_person", _unsupported_first_send)
    root = tmp_path / "instance"
    setup_request = "连接飞书并说明还需要我做什么。"
    settle_request = "Read the completed scan."
    activate_request = "Activate the verified setup person."
    report_request = "Read the completed activation."
    selected: NativeCommunicationInference | ActivationInference
    if native_execution():
        native = NativeCommunicationInference()
        native.answer_when(
            setup_request,
            _native_turn(
                SPARE_SETUP_TURN.summary,
                SPARE_SETUP_TURN.code.removesuffix("await suspend()\n"),
                SCAN_TURN.code.removesuffix("await suspend()\n"),
                "await settled.handle()",
            ),
        )
        native.answer_when(
            settle_request, execute_python_turn("Wait for the scan.", "await settled")
        )
        native.answer_when(
            activate_request,
            _ACTIVATE.replace("await suspend()", "await activation.handle()"),
        )
        native.answer_when(report_request, _READ_CONNECTED)
        selected = native
    else:
        selected = ActivationInference(
            (
                SPARE_SETUP_TURN,
                SCAN_TURN,
                _ACTIVATE,
                _READ_ACTION,
                _READ_CONNECTED,
                execute_python_turn("Finish the connection report.", "return True"),
            ),
            _ACTIVATE,
            _READ_CONNECTED,
        )
    with selected as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            try:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=setup_request,
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                        ),
                    ),
                    idempotency_key=IdempotencyKey("im-user-action"),
                )
                assert isinstance(created, Success), created
                context_id = ContextId(str(created.unwrap().context_id))
                host_state = host_server_state(host.app)
                await marked(root, context_id, SETTLED_MARKER)
                scanned.set()
                if isinstance(inference, NativeCommunicationInference):
                    await wait_for_communication_code(host_state, str(context_id), 1)
                    await post_directed_message(host, str(context_id), settle_request)
                    await wait_for_communication_code(host_state, str(context_id), 2)
                else:
                    assert await anyio.to_thread.run_sync(
                        inference.activation_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                snapshot = host_server_state(host.app).services.runtime.resident_state(
                    context_id
                )
                (account,) = (
                    admission.account
                    for configuration in snapshot.record.declarations.plugin_configurations
                    if str(configuration.name) == "feishu"
                    for admission in configuration.credential_admissions
                    if admission.account.profile_name == "work"
                )
                revision = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/permissions"
                )
                assert revision.status_code == 200, revision.text
                granted = await host.http.patch(
                    f"/ui-api/v1/contexts/{context_id}/permissions",
                    headers={"Idempotency-Key": "grant-user-action-account"},
                    json={
                        "expected_revision": revision.json()["revision"],
                        "permissions": {
                            "rules": [
                                {
                                    "object": account.model_dump(mode="json"),
                                    "level": "read_write",
                                    "lifetime": "task",
                                }
                            ]
                        },
                    },
                )
                assert granted.status_code == 200, granted.text
                if isinstance(inference, NativeCommunicationInference):
                    await post_directed_message(host, str(context_id), activate_request)
                    await wait_for_communication_code(host_state, str(context_id), 3)
                    notices = await wait_for_delivery_inputs(
                        host_state, str(context_id), inference
                    )
                    [abandoned] = [
                        notice["body"]
                        for notice in notices
                        if notice["kind"] == "communication.delivery_abandoned"
                    ]
                    assert isinstance(abandoned, dict)
                    required_action = abandoned["activation"]
                else:
                    inference.activation_released.set()
                    await marked(root, context_id, _ACTION_MARKER)
                    action = json.loads(
                        await read_test_contextdir_file(
                            root, context_id, _ACTION_MARKER
                        )
                    )
                    assert action["still_pending"] is True
                    assert action["ready_notices"] == 0
                    required_action = action["action"]
                assert required_action == {
                    "platform": "feishu",
                    "name": "work",
                    "reason": "bot_first_unavailable",
                    "required_user_action": "send_first_message",
                }
                pending = host_server_state(host.app).services.runtime.resident_state(
                    context_id
                )
                (activation,) = (
                    operation
                    for operation in pending.operations.operations
                    if operation.request.name == "im.activation"
                )
                assert activation.outcome is None
                if isinstance(inference, NativeCommunicationInference):
                    assert not any(
                        frame.meta.name == HANDLE_READY
                        and decode_handle_ready(
                            frame.body, schema_version=frame.schema_version
                        ).operation_id
                        == activation.operation_id
                        for frame in pending.inbox.all_entries()
                    )
                work = next(
                    double for double in doubles if double.app_id == "cli_scanned"
                )
                assert work.greeted == [SCANNER_OPEN_ID]
                assert work.sent == []
                incoming = IMEvent(
                    chat_id="oc_required_action",
                    sender_id=SCANNER_OPEN_ID,
                    sender_name="Person",
                    text="A first incoming message.",
                    message_id="required-action-first",
                    chat_type=IMChatType.DIRECT,
                    raw={},
                )
                work.inbound.put_nowait(incoming)
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context_id),
                    predicate=lambda current: current.operations.require(
                        activation.operation_id
                    ).outcome
                    is not None,
                    what="the first message completes the pending activation",
                )
                assert (
                    state.operations.require(activation.operation_id).outcome
                    is OperationOutcome.SUCCEEDED
                )
                if isinstance(inference, NativeCommunicationInference):
                    await post_directed_message(host, str(context_id), report_request)
                    await wait_for_communication_code(
                        host_server_state(host.app), str(context_id), 4
                    )
                    report = await read_written_json_object(
                        root, context_id, context="IM required action final result"
                    )
                else:
                    assert await anyio.to_thread.run_sync(
                        inference.report_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    inference.report_released.set()
                    result = await wait_for_store_completion(
                        host.store_root, SdkContextId(str(context_id))
                    )
                    assert isinstance(result, Success), result
                    report = await read_written_json_object(
                        root,
                        context_id,
                        context="IM required action final result",
                        step_index=4,
                    )
                assert report == {
                    "status": "attached_by_first_message",
                    "session": incoming.chat_id,
                    "verified": False,
                }
                final = host_server_state(host.app).services.runtime.resident_state(
                    context_id
                )
                assert (
                    sum(
                        isinstance(message.content, TextMessageContent)
                        and message.content.text == incoming.text
                        for message in final.communication.all_messages()
                    )
                    == 1
                )
                assert work.greeted == [SCANNER_OPEN_ID]
                assert work.sent == []
            finally:
                if isinstance(inference, ActivationInference):
                    inference.activation_released.set()
                    inference.report_released.set()
