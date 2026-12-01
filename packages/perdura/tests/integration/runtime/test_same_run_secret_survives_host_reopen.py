"""A recovered Context consumes its own new secret through the real shell boundary."""

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_result
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.secrets")]

_STORE_AND_WAIT = execute_python_turn(
    "Save a reference and wait for a message across the Host restart.",
    """stored = await workspace.secrets.store("restart-credential", "restart-secret-bytes")
wake = await events.subscribe(
    source=events.source.timer.after(3600.0),
    action=events.action.msg(text="restart backstop"),
)
await suspend()""",
)
_READ_AFTER_REOPEN = execute_python_turn(
    "Consume the persisted reference in the recovered Context.",
    """session = await shell.new_session()
held = await (await session.spawn(
    ["bash", "-c", 'printf %s "$HELD"'],
    env={"HELD": stored}, timeout=30,
)).get()
report = {"exit_code": held["exit_code"], "stdout": held["stdout"]}""",
)


async def test_new_secret_is_usable_by_the_context_after_host_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _STORE_AND_WAIT,
            _READ_AFTER_REOPEN,
            execute_python_turn("Return the recovered observation.", "return report"),
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Save and consume a new reference across restart",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("same-run-secret-restart"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.context_id,
                predicate=lambda snapshot: any(
                    run.phase is RunPhase.WAITING for run in snapshot.runs
                ),
                what="the Context execution to suspend",
            )
        async with open_lane_host(store_root) as reopened:
            sent = await reopened.sdk.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Read the reference saved before restart."),
                idempotency_key=IdempotencyKey("same-run-secret-restart-wake"),
            )
            assert isinstance(sent, Success), sent
            result = await wait_for_context_result(
                reopened.sdk, ContextId(started.context_id)
            )
            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is ContextGoalStatus.RETURNED, run.error
            assert run.output == {"exit_code": 0, "stdout": "[redacted-secret]"}
        assert inference.request_count == 3
