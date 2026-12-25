"""A public setup replacement cannot read the previous account's first input."""

import threading
from collections import deque

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.context_view import view_context
from helpers.conversation_runs import post_directed_message
from helpers.execution_path import native_execution
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.im_activation import (
    FIRST_MESSAGE,
    TYPED_SETUP_TURN,
    FeishuDouble,
    install_feishu_doubles,
)
from helpers.native_communication_inference import (
    NativeCommunicationInference,
    wait_for_communication_code,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.gateway import InboundMessageAttachment
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.abi.plugin.resource import MediaType
from perdura.kernel.communication.models import TextMessageContent
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.gateway")

_REPLACE = execute_python_turn(
    "Replace the account through the same profile's public setup.",
    """assert (await setup)["status"] == "completed"
replacement = comms.feishu.setup.begin(name="work", scope="context", app_id="cli_replacement", app_secret="test-only")
await suspend()
""",
)
_RECONNECT = execute_python_turn(
    "Reconnect the profile after replacing its authenticated account.",
    """assert (await replacement)["status"] == "completed"
profile = next(p for p in await comms.list_configured() if p.name == "work")
await profile.disconnect()
again = await comms.feishu.setup.begin(name="work", scope="context", app_id="cli_replacement", app_secret="test-only")
assert again["status"] == "completed"
""",
)
_ACTIVATE = execute_python_turn(
    "Bind only the replacement account's explicitly authorized conversation.",
    """assert (await replacement)["status"] == "completed"
profile = next(p for p in await comms.list_configured() if p.name == "work")
activation = profile.activate_for_context(chat_id="oc_direct", greeting="Connected.")
await suspend()
""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Joins this module's fixed Feishu replacement scripts into one native turn; no process or installer is generated.",
)
def _native_turn(summary: str, *codes: str) -> ExecutePythonTurn:
    return execute_python_turn(summary, "".join(codes))


_FINISH = execute_python_turn(
    "Finish after the replacement acknowledgement.",
    """assert (await activation)["status"] == "connected"
await item.complete()
return True
""",
)


class _ReplacementInference(QueuedInferenceServer):
    def __init__(self):
        turns = (TYPED_SETUP_TURN, _REPLACE, _RECONNECT, _ACTIVATE, _FINISH)
        super().__init__(turns)
        self.responses = deque(turns)
        self.replace_requested = threading.Event()
        self.replace_released = threading.Event()
        self.activate_requested = threading.Event()
        self.activate_released = threading.Event()

    def _select_response(self):
        turn = self.responses.popleft()
        for selected, requested, released in (
            (_REPLACE, self.replace_requested, self.replace_released),
            (_ACTIVATE, self.activate_requested, self.activate_released),
        ):
            if turn is selected:
                requested.set()
                if not released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    raise TimeoutError(
                        "The public replacement handshake did not finish"
                    )
        return turn


async def _wait(event):
    assert await anyio.to_thread.run_sync(
        event.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
    )


def _account(state):
    [account] = [
        admission.account
        for configuration in state.record.declarations.plugin_configurations
        if str(configuration.name) == "feishu"
        for admission in configuration.credential_admissions
        if admission.account.profile_name == "work"
    ]
    return account


@pytest.mark.anyio
async def test_replacement_account_cannot_replay_the_previous_accounts_discovery(
    tmp_path, monkeypatch
):
    root = tmp_path / "instance"
    # A new account's credentials replace the live receiver as soon as setup
    # commits them, and the Agent's later reconnect starts another one, so the
    # replacement account can have several receivers over time; only the one
    # still connected receives its conversation.
    connected_now: list[FeishuDouble] = []
    connect = FeishuDouble.connect
    disconnect = FeishuDouble.disconnect

    async def connected(adapter):
        await connect(adapter)
        connected_now.append(adapter)

    async def disconnected(adapter):
        if adapter in connected_now:
            connected_now.remove(adapter)
        await disconnect(adapter)

    monkeypatch.setattr(FeishuDouble, "connect", connected)
    monkeypatch.setattr(FeishuDouble, "disconnect", disconnected)
    doubles = install_feishu_doubles(monkeypatch, threading.Event())
    setup_request = "Connect the replacement IM account"
    replace_request = "Replace the configured IM account."
    activate_request = "Activate the replacement account."
    selected: NativeCommunicationInference | _ReplacementInference
    if native_execution():
        native = NativeCommunicationInference()
        native.answer_when(
            setup_request, TYPED_SETUP_TURN.replace("await suspend()", "await setup")
        )
        native.answer_when(
            replace_request,
            _native_turn(
                _REPLACE.summary,
                _REPLACE.code.removesuffix("await suspend()\n"),
                _RECONNECT.code,
            ),
        )
        native.answer_when(
            activate_request,
            _native_turn(
                _ACTIVATE.summary,
                _ACTIVATE.code.removesuffix("await suspend()\n"),
                _FINISH.code.replace("return True", "True"),
            ),
        )
        selected = native
    else:
        selected = _ReplacementInference()
    with selected as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            try:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=setup_request,
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=[],
                        ),
                    ),
                    idempotency_key=IdempotencyKey("replace-im-account"),
                )
                assert isinstance(created, Success), created
                context_id = ContextId(str(created.unwrap().context_id))
                runtime = host_server_state(host.app).services.runtime
                if isinstance(inference, NativeCommunicationInference):
                    await wait_for_communication_code(
                        host_server_state(host.app), str(context_id), 1
                    )
                else:
                    await _wait(inference.replace_requested)
                original = _account(await view_context(runtime, context_id))
                transport_a = next(
                    d for d in doubles if d.app_id == original.account_identity
                )
                secret_input = FIRST_MESSAGE.model_copy(
                    update={
                        "text": "Private first input belonging to the original account",
                        "attachments": (
                            InboundMessageAttachment(
                                name="original.txt",
                                content_type=MediaType("text/plain"),
                                content=b"original account attachment",
                            ),
                        ),
                    }
                )
                transport_a.inbound.put_nowait(secret_input)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport_a.ingress_consumed.wait()
                [retained] = runtime.state.gateways.im_discoveries
                assert retained.header.account == original
                assert retained.packet_resource_id is not None
                if isinstance(inference, NativeCommunicationInference):
                    await post_directed_message(host, str(context_id), replace_request)
                    await wait_for_communication_code(
                        host_server_state(host.app), str(context_id), 2
                    )
                else:
                    inference.replace_released.set()
                    await _wait(inference.activate_requested)
                replacement = _account(await view_context(runtime, context_id))
                assert replacement.account_identity != original.account_identity
                assert replacement.profile_name == original.profile_name
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not any(
                        d.app_id == replacement.account_identity for d in connected_now
                    ):
                        await anyio.sleep(0.01)
                [transport_b] = [
                    d for d in connected_now if d.app_id == replacement.account_identity
                ]
                transport_b.inbound.put_nowait(
                    FIRST_MESSAGE.model_copy(
                        update={
                            "text": "Replacement account discovery",
                            "message_id": "replacement-first",
                        }
                    )
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport_b.ingress_consumed.wait()
                counterpart = MessagingCounterpartPermissionObject(
                    instance_id=replacement.instance_id,
                    account=replacement,
                    counterpart_kind=MessagingCounterpartKind.CHAT,
                    counterpart_id="oc_direct",
                )
                current = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/permissions"
                )
                assert current.status_code == 200, current.text
                granted = await host.http.patch(
                    f"/ui-api/v1/contexts/{context_id}/permissions",
                    headers={"Idempotency-Key": "authorize-replacement-only"},
                    json={
                        "expected_revision": current.json()["revision"],
                        "permissions": {
                            "rules": [
                                {
                                    "object": obj.model_dump(mode="json"),
                                    "level": "read_write",
                                    "lifetime": "task",
                                }
                                for obj in (replacement, counterpart)
                            ]
                        },
                    },
                )
                assert granted.status_code == 200, granted.text
                if isinstance(inference, NativeCommunicationInference):
                    await post_directed_message(host, str(context_id), activate_request)
                    await wait_for_communication_code(
                        host_server_state(host.app), str(context_id), 3
                    )
                else:
                    inference.activate_released.set()
                    completed = await wait_for_store_completion(
                        host.store_root, SdkContextId(str(context_id))
                    )
                    assert isinstance(completed, Success), completed
                    assert completed.unwrap().status is RunOutcomeStatus.RETURNED, (
                        completed
                    )
                state = await view_context(runtime, context_id)
                assert not any(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == secret_input.text
                    for message in state.messages
                )
                assert not any(
                    attachment.name == "original.txt"
                    for message in state.messages
                    for attachment in message.attachments
                )
                remaining = runtime.state.gateways.im_discoveries
                assert any(record == retained for record in remaining)
                assert transport_a.sent == []
                assert len(transport_b.sent) == 1
            finally:
                if isinstance(inference, _ReplacementInference):
                    inference.replace_released.set()
                    inference.activate_released.set()
