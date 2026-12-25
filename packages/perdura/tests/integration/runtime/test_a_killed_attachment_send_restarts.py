"""A committed attachment and its pending delivery survive the loss of a Host."""

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_served_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.messaging")

_SEND = code_tool_turn(
    "Attach the inspection notes.",
    """notes = me.agentdir / "inspection.md"
with (me.agentdir / "send-code-count").open("a") as count:
    count.write("1")
notes.write_text("# Inspection notes")
await me.dashboard.send("Inspection notes attached.", files=[notes])""",
)


def _host_at_committed_send(root: Path, connection: Connection, cut: str) -> None:
    original = ContextSupervisor.submit

    async def submit(
        self: ContextSupervisor, context_id: ContextId, command: Command, **kwargs
    ) -> AppendReceipt:
        receipt = await original(self, context_id, command, **kwargs)
        data = command.data
        if isinstance(data, PostCommunicationMessage) and data.attachments:
            hold_host_at_cut(connection, str(context_id).encode())
        return receipt

    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ContextSupervisor, "submit", submit)
            async with open_served_lane_host(root) as host:
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Send the inspection notes.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("attachment-crash-create"),
                )
                assert isinstance(created, Success), created
                await anyio.sleep_forever()

    asyncio.run(run())


@pytest.mark.anyio
async def test_committed_attachment_is_delivered_once_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    # The next start replays the inference that sent. How its code ended is the
    # result of its call, so that inference reads it and nothing else wakes.
    async with scripted_inference(
        root,
        monkeypatch,
        (_SEND, "The notes were already sent."),
    ) as inference:
        context_id = ContextId(
            (
                await kill_host_at_cut(_host_at_committed_send, root, "after-post")
            ).decode()
        )
        async with open_served_lane_host(root) as host:
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    delivery.phase is DeliveryPhase.SUCCEEDED
                    for delivery in state.delivery.deliveries
                ),
                what="the pending message to be delivered after restart",
            )
            channel = operator_channel_id(context_id)
            messages = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel}/messages"
            )
            messages.raise_for_status()
            (sent,) = [
                item for item in messages.json()["messages"] if item["attachments"]
            ]
            (attachment,) = sent["attachments"]
            resource = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/resources/{attachment['resource_id']}"
            )
            resource.raise_for_status()
            assert resource.text == "# Inspection notes"
            (delivery,) = [
                delivery
                for delivery in state.delivery.deliveries
                if delivery.message_id == sent["message_id"]
            ]
            assert delivery.completed_attempts == 1
            assert [
                path.read_text()
                for path in root.glob("contexts/*/shared/send-code-count")
            ] == ["1"]
            await inference.await_script_consumed()
            (_, replayed) = inference.received_payloads
            assert "The Host stopped while this CodeRun ran" in json.dumps(replayed)
