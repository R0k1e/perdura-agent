"""A spawn subscription paused by three failed runs resumes when its Agent asks.

A real Host, sandbox and Schedule service run the timer; the Agent's turns are
scripted. Its command counts its runs in a workspace file and exits with that
count through the fourth run, so the first three runs fail and pause it, and
quietly after it. The Agent resumes it on the item that says it paused, and the
next firing runs: its item reports the fourth run, and the Agent cancels the
subscription there. The timer has far more firings than the test can use: a
firing that comes while a run is still going and another waits behind it is
dropped yet counted, and a slow runner must not exhaust the subscription before
the Agent cancels it, so the test does not depend on how long a run takes.
Items are read as the Agent reads them, by gist values.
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
    reason="Emit a fixed events.subscribe program; the subscription's literal bash command only counts its runs in a workspace file and exits with that count through the fourth run, and with zero after it.",
)
def _subscribe_program():
    return execute_python_turn(
        "Subscribing a scheduled command that fails three times, then parking.",
        """runs = await events.subscribe(
    source=events.source.timer.every(2.0, max_fires=1000),
    action=events.action.spawn(
        ["bash", "-c", 'n=$(( $(cat runs.txt 2>/dev/null || echo 0) + 1 )); echo $n > runs.txt; if [ $n -le 4 ]; then exit $n; fi']
    ),
)
seen = []
resumed = None
cancelled = None
await suspend()""",
    )


_RECORD_PROGRAM = execute_python_turn(
    "Recording what my scheduled command reported.",
    """import json
from pathlib import Path

seen.extend(
    item.gist
    for item in me.mailbox[me.step]
    if isinstance(item.gist, dict) and item.gist.get("subscription_id") == runs.subscription_id
)
if resumed is None and any(gist.get("pause_reason") for gist in seen):
    paused_rows = [row for row in await events.list_subscriptions() if row["subscription_id"] == runs.subscription_id]
    resumed = {"paused_status": paused_rows[0]["status"], "result": await runs.resume(), "after_items": len(seen)}
after = seen[resumed["after_items"]:] if resumed is not None else []
done = any((gist.get("result") or {}).get("exit_code", 0) > 3 for gist in after)
if done and cancelled is None:
    cancelled = await runs.unsubscribe()
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps({"seen": seen, "resumed": resumed, "cancelled": cancelled}), encoding="utf-8"
)
if not done:
    await suspend()
return 'collected'""",
)


async def test_a_paused_spawn_subscription_resumes_and_its_next_firing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_subscribe_program(), *(_RECORD_PROGRAM,) * 8)
    ):
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Run a scheduled command and resume it if it pauses",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("paused-spawn-resumes"),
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
                context="paused spawn report",
            )
            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/events")
            assert listed.status_code == 200, listed.text

    seen = report["seen"]
    resumed = report["resumed"]
    assert isinstance(seen, list) and isinstance(resumed, dict), report
    assert resumed["paused_status"] == "paused"
    assert resumed["result"] == {"status": "active"}
    before = seen[: resumed["after_items"]]
    after = seen[resumed["after_items"] :]
    assert [gist["result"]["exit_code"] for gist in before] == [1, 2, 3]
    assert [gist["pause_reason"] for gist in before] == [
        None,
        None,
        "consecutive_failures",
    ]
    assert after, report
    assert after[0]["result"]["exit_code"] == 4
    assert after[0]["pause_reason"] is None
    assert report["cancelled"] == {"status": "cancelled"}, report
    (row,) = [row for row in listed.json() if row["origin"] == "agent"]
    assert row["status"] == "cancelled", row
    assert row["pause_reason"] is None, row
