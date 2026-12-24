"""A recovered Context consumes its own new secret through the real shell boundary."""

from pathlib import Path

import pytest
from helpers.host_context_observation import (
    describe_context_progress,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.secrets")]

# The code ends after saving; the Context's namespace keeps `stored` across
# the Host restart for the inference the next message starts.
_STORE = execute_python_turn(
    "Save a reference for the next message.",
    """stored = await workspace.secrets.store("restart-credential", "restart-secret-bytes")""",
)
_READ_AFTER_REOPEN = execute_python_turn(
    "Consume the persisted reference in the recovered Context.",
    """session = await shell.new_session()
held = await (session.spawn(
    ["bash", "-c", 'printf %s "$HELD"'],
    env={"HELD": stored}, timeout=30,
))
report = {"exit_code": held["exit_code"], "stdout": held["stdout"]}
"""
    + written_report_return(),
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
            _STORE,
            "The reference is saved.",
            _READ_AFTER_REOPEN,
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Save and consume a new reference across restart",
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
                predicate=parked,
                what="the Context's first inference to end",
            )
        async with open_lane_host(store_root) as reopened:
            sent = await reopened.sdk.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Read the reference saved before restart."),
                idempotency_key=IdempotencyKey("same-run-secret-restart-wake"),
            )
            assert isinstance(sent, Success), sent
            read = await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=started.context_id,
                predicate=lambda state: len(state.code_runs.settled) == 2
                and parked(state),
                what="the next inference to read the saved reference",
            )
            assert all(
                item.outcome is CodeRunOutcome.SUCCEEDED
                for item in read.code_runs.settled
            ), describe_context_progress(read)
            assert await read_written_json_object(
                store_root,
                ContextId(started.context_id),
                context="the reference read after reopen",
            ) == {"exit_code": 0, "stdout": "[redacted-secret]"}
        assert inference.all_scripted_responses_sent.is_set()
