"""An Inference that ran full goes on with every message it had taken.

The person writes twice while the Agent is busy, so the next Inference takes
both messages. Its context then runs full. After the Maintenance that follows,
the Inference that goes on is told of both.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

pytestmark = pytest.mark.anyio

_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": (
                "This model's maximum context length is 200000 tokens. However, "
                "your messages resulted in 231456 tokens."
            ),
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)
_MAINTENANCE = "This inference is Maintenance"
_CONTINUED = "You were working on these inputs when your context became full."


def _input(payload: object) -> str:
    """The input section of the request's volatile message."""

    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    texts = [str(message.get("content")) for message in messages]
    volatile = next((text for text in reversed(texts) if "[Input]" in text), "")
    return volatile[volatile.rfind("[Input]") :] if volatile else ""


class _MaintainingServer(QueuedInferenceServer):
    """A scripted model that ends every Maintenance inference at once."""

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in _input(request.payload):
            return "Maintained."
        return super()._answer_outside_the_script(request)


async def test_a_continued_inference_names_every_message_it_had_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    progress = execute_python_turn("Printing one line.", 'print("a line of progress")')
    with _MaintainingServer(("Opened.", progress, _OVERFLOW, "Done.")) as inference:
        inference.hold_first_response()
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="answer each message",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("two-inputs"),
            )
            assert isinstance(created, Success), created
            opened = created.unwrap()
            # Both come while the first Inference is answered.
            await anyio.to_thread.run_sync(
                inference.first_response_requested.wait,
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            sent = []
            for text in ("first request", "second request"):
                answer = await host.sdk.channels.send_message(
                    ContextId(str(opened.context_id)),
                    ChannelId(str(opened.channel_id)),
                    MessageRequest(message=text),
                    idempotency_key=IdempotencyKey(text),
                )
                assert isinstance(answer, Success), answer
                sent.append(str(answer.unwrap().message_id))
            inference.release_first_response()
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not any(
                    _CONTINUED in _input(one) for one in inference.received_payloads
                ):
                    await anyio.sleep(0.1)
            context_id = str(opened.context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: len(state.inference_facts) == 4
                and state.latest_phase is RunPhase.SUCCEEDED,
                what="the continued inference to finish after Maintenance",
            )
            url = f"/ui-api/v1/contexts/{context_id}/inferences"
            listed = await host.http.get(url)
            assert listed.status_code == 200, listed.text
            continuation, maintenance, first, opening = listed.json()["items"]
            detail = await host.http.get(f"{url}/{continuation['inference_id']}")
            assert detail.status_code == 200, detail.text

    inputs = [_input(payload) for payload in inference.received_payloads]
    asked = [text for text in inputs if _MAINTENANCE not in text]
    assert any(all(one in text for one in sent) for text in asked), asked
    (continued,) = (text for text in asked if _CONTINUED in text)
    assert [one for one in sent if one not in continued] == [], continued
    assert maintenance["maintenance"] is True
    assert all(
        item.get("first_inference_id") is None for item in (opening, first, maintenance)
    )
    assert continuation["first_inference_id"] == first["inference_id"]
    assert detail.json()["inference"]["first_inference_id"] == first["inference_id"]


async def test_retry_after_a_failed_continuation_starts_a_separate_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    progress = execute_python_turn("Check a bill.", 'print("Bill reviewed")')
    with _MaintainingServer((progress, _OVERFLOW, _OVERFLOW, "Done.")) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Check both bills",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("check-bills"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.inference_needing_attention is not None,
                what="the continued inference to fail on its first request",
            )
            url = f"/ui-api/v1/contexts/{context_id}"
            state = await host.http.get(f"{url}/state")
            assert state.status_code == 200, state.text
            retried = await host.http.post(
                f"{url}:retry",
                json={"expected_revision": state.json()["control_revision"]},
                headers={"Idempotency-Key": "try-again"},
            )
            assert retried.status_code == 200, retried.text
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: len(state.inference_facts) == 4
                and state.latest_phase is RunPhase.SUCCEEDED,
                what="the retry to finish",
            )
            listed = await host.http.get(f"{url}/inferences")
            assert listed.status_code == 200, listed.text
            retry, failed, maintenance, first = listed.json()["items"]
            assert failed["phase"] == "failed"
            assert failed["first_inference_id"] == first["inference_id"]
            assert maintenance["maintenance"] is True
            assert retry.get("first_inference_id") is None
