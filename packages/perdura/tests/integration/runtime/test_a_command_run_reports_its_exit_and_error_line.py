"""A scheduled command's run reads with its exit status and first error line.

A real Host, sandbox and Schedule service run the timer; the Agent's turns are
scripted. The subscription's command writes two lines to standard error and
exits 2. The Dashboard's activity for that subscription states the run's exit
status and the first of those lines, which is what the subscription detail
lists among its recent runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed events.subscribe program; the subscription's literal bash command only writes two fixed lines to standard error and exits 2.",
)
def _subscribe_program():
    return execute_python_turn(
        "Subscribing a scheduled command that fails once, then parking.",
        """runs = await events.subscribe(
    source=events.source.timer.every(0.5, max_fires=1),
    action=events.action.spawn(["bash", "-c", "echo '' >&2; echo 'inbox: permission denied' >&2; echo 'second line' >&2; exit 2"]),
)
await suspend()""",
    )


_RECORD_PROGRAM = execute_python_turn(
    "Waiting for my scheduled command's run.",
    """import json
from pathlib import Path

reported = [
    item.gist
    for item in me.mailbox[me.step]
    if isinstance(item.gist, dict)
    and item.gist.get("subscription_id") == runs.subscription_id
    and item.gist.get("result") is not None
]
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps({"subscription_id": runs.subscription_id, "reported": reported}),
    encoding="utf-8",
)
if not reported:
    await suspend()
return 'collected'""",
)


async def test_a_failed_command_run_states_its_exit_status_and_first_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_subscribe_program(), *(_RECORD_PROGRAM,) * 3)
    ):
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Run a scheduled command once",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("command-run-exit-line"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            finished = await wait_for_context_completion(
                host.sdk, ContextId(context_id)
            )
            assert isinstance(finished, Success), finished
            assert finished.unwrap().execution_status is ContextExecutionStatus.IDLE, (
                finished.unwrap().execution_error
            )
            report = await read_written_json_object(
                store_root,
                RuntimeContextId(context_id),
                context="command run report",
            )
            subscription_id = report["subscription_id"]
            activity = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/events/activity",
                params={"event_id": subscription_id},
            )
            assert activity.status_code == 200, activity.text

    (run,) = [item for item in activity.json() if item["kind"] == "fired"]
    assert run["outcome"] == "succeeded"
    assert run["execution"]["kind"] == "spawn"
    assert run["execution"]["exit_code"] == 2
    assert run["execution"]["stderr_line"] == "inbox: permission denied"
