"""A message whose Run failed reads as failed, whatever later work does.

A temporary Host with scripted inference lets the Run one message starts take
one CodeRun, holds its next model request and then refuses it, so the failure
ends the inference after the CodeRun that took the message in. A newer message's
Run is answered, and its inference claims the message the failed one left. The
Dashboard's open channel event stream and its message read state, on each
message's delivery, whether the Run that took it in failed for good.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

import anyio
import anyio.abc
import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.http_sdk_lane_app import LaneHost, open_served_lane_host
from helpers.queued_inference import (
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_LOOKS = code_tool_turn("Looking first.", 'print("looking")')
_REFUSED = ProviderRefusal(status=400, body={"error": {"message": "refused"}})
_ANSWERS = code_tool_turn(
    "Answering.",
    "page = await me.dashboard.messages()\n"
    'request = next(row for row in page["messages"] if row["data"].get("text") == "Then do this instead")\n'
    'await me.get(request["message_id"]).reply("done")',
)


class _HeldRefusal(QueuedInferenceServer):
    """Holds the refused request open until the test releases it."""

    def __init__(self, responses: Sequence[ScriptedTurn]) -> None:
        super().__init__(responses)
        self.refusal_requested = threading.Event()
        self.refusal_released = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        response = super()._select_response()
        if response is _REFUSED:
            self.refusal_requested.set()
            self.refusal_released.wait()
        return response


def _channel_path(context_id: str) -> str:
    channel = operator_channel_id(ContextId(context_id))
    return f"/ui-api/v1/contexts/{context_id}/channels/{channel}"


async def _page(host: LaneHost, context_id: str) -> dict[str, object]:
    page = await host.http.get(f"{_channel_path(context_id)}/messages")
    assert page.status_code == 200, page.text
    return page.json()


def _deliveries(message: dict[str, object]) -> set[tuple[str, bool]]:
    rows = message["inference_inbox_deliveries"]
    assert isinstance(rows, list)
    return {(row["inference_id"], row["inference_failed"]) for row in rows}


def _message(page: dict[str, object], text: str) -> dict[str, object]:
    messages = page["messages"]
    assert isinstance(messages, list)
    (message,) = [item for item in messages if item["data"].get("text") == text]
    return message


async def test_a_message_whose_run_failed_reads_failed_after_newer_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    with _HeldRefusal((_LOOKS, _REFUSED, _ANSWERS, "Done.")) as inference:
        try:
            await configure_local_provider(store_root, inference.port, monkeypatch)
            async with open_served_lane_host(store_root) as host:
                context_id = await personal_context_id(host)
                stream_cursor = (await _page(host, context_id))["stream_cursor"]
                streamed: list[dict[str, object]] = []
                seen = anyio.Condition()

                async def watch_the_conversation(
                    *, task_status: anyio.abc.TaskStatus[None]
                ) -> None:
                    async with host.http.stream(
                        "GET",
                        f"{_channel_path(context_id)}/events",
                        params={"after_cursor": stream_cursor},
                    ) as stream:
                        task_status.started()
                        async for line in stream.aiter_lines():
                            if line.startswith("data: "):
                                async with seen:
                                    streamed.append(
                                        json.loads(line.removeprefix("data: "))
                                    )
                                    seen.notify_all()

                async def streamed_until(
                    found: Callable[[dict[str, object]], bool],
                ) -> dict[str, object]:
                    async with seen:
                        while True:
                            match = next(
                                (item for item in streamed if found(item)), None
                            )
                            if match is not None:
                                return match
                            await seen.wait()

                async with anyio.create_task_group() as tasks:
                    await tasks.start(watch_the_conversation)
                    message_id = await post_directed_message(
                        host, context_id, "Please do the thing"
                    )
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await anyio.to_thread.run_sync(
                            inference.refusal_requested.wait, abandon_on_cancel=True
                        )
                        # The Inference that answers the message still works: the
                        # stream names its Run, not failed. The input is consumed
                        # only when that Inference ends.
                        working = await streamed_until(
                            lambda item: item["message_id"] == message_id
                            and any(
                                not row["inference_failed"]
                                for row in item["inference_inbox_deliveries"]
                            )
                        )
                        (failed_run,) = {run_id for run_id, _ in _deliveries(working)}
                        inference.refusal_released.set()
                        # The next model request's failure ends the Run: the open stream
                        # restates the message with its Run failed.
                        await streamed_until(
                            lambda item: item["message_id"] == message_id
                            and (failed_run, True) in _deliveries(item)
                        )
                    tasks.cancel_scope.cancel()

                later_run = await converse(host, context_id, "Then do this instead")
                page = await _page(host, context_id)
        finally:
            inference.refusal_released.set()

    assert later_run != failed_run
    # The next inference claims the input the failed one left, and reads it.
    assert _deliveries(_message(page, "Please do the thing")) == {
        (failed_run, True),
        (later_run, False),
    }
    assert _deliveries(_message(page, "Then do this instead")) == {(later_run, False)}
