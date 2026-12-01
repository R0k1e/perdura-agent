"""A person resumes a paused scheduled command from the Dashboard.

A real Host, sandbox and Schedule service run the timer; the Agent's turns are
scripted. The subscription's command counts its runs in a workspace file and
exits with that count, so its first three runs fail and pause it. The Agent
does not resume it. The person resumes it through the Dashboard API, and the
next firing runs: the Agent's item reports the fourth run, and its failure
does not pause the subscription again, because resuming reset the count. Once
the person stops the subscription, a new resume is refused, while a replay of
the first resume request still answers what it answered.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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
    reason="Emit a fixed events.subscribe program; the subscription's literal bash command only counts its runs in a workspace file and exits with that count.",
)
def _subscribe_program():
    return execute_python_turn(
        "Subscribing a scheduled command that fails three times, then parking.",
        """runs = await events.subscribe(
    source=events.source.timer.every(1.0, max_fires=20),
    action=events.action.spawn(
        ["bash", "-c", 'n=$(( $(cat runs.txt 2>/dev/null || echo 0) + 1 )); echo $n > runs.txt; exit $n']
    ),
)
seen = []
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
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps({"seen": seen, "subscription_id": runs.subscription_id}), encoding="utf-8"
)
if not any((gist.get("result") or {}).get("exit_code", 0) > 3 for gist in seen):
    await suspend()
return 'collected'""",
)


async def _agent_rule_when(
    host: LaneHost, context_id: str, holds: Callable[[dict[str, Any]], bool]
) -> dict[str, Any]:
    """The Agent's rule once it reads as ``holds`` asks; runs keep firing meanwhile."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/events")
            assert listed.status_code == 200, listed.text
            rules = [row for row in listed.json() if row["origin"] == "agent"]
            if rules and holds(rules[0]):
                return rules[0]
            await anyio.sleep(0.2)


def _ended_run_after_resume(rule: dict[str, Any]) -> bool:
    run = rule.get("last_run")
    return isinstance(run, dict) and (run.get("exit_code") or 0) >= 4


async def test_a_person_resumes_a_paused_subscription_and_its_next_firing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_subscribe_program(), *(_RECORD_PROGRAM,) * 8)
    ):
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Run a scheduled command",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("person-resumes-paused"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            paused = await _agent_rule_when(
                host, context_id, lambda rule: rule["status"] == "paused"
            )
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/events/{paused['event_id']}/resume",
                headers=headers("resume-paused", "resume-paused"),
            )
            assert resumed.status_code == 200, resumed.text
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
                context="resumed command report",
            )
            after = await _agent_rule_when(host, context_id, _ended_run_after_resume)
            stopped = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/events/{paused['event_id']}/cancel",
                headers=headers("stop-resumed", "stop-resumed"),
            )
            assert stopped.status_code == 200, stopped.text
            ended = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/events/{paused['event_id']}/resume",
                headers=headers("resume-ended", "resume-ended"),
            )
            replayed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/events/{paused['event_id']}/resume",
                headers=headers("resume-paused-replay", "resume-paused"),
            )

    assert paused["pause_reason"] == "consecutive_failures"
    assert paused["last_run"]["exit_code"] == 3
    assert resumed.json() == {
        "status": "active",
        "context_id": context_id,
        "event_id": paused["event_id"],
    }
    seen = report["seen"]
    assert isinstance(seen, list), report
    runs = [gist for gist in seen if isinstance(gist.get("result"), dict)]
    assert [gist["result"]["exit_code"] for gist in runs[:4]] == [1, 2, 3, 4]
    assert [gist["pause_reason"] for gist in runs[:4]] == [
        None,
        None,
        "consecutive_failures",
        None,
    ]
    assert after["last_run"]["fired_at"] > paused["last_run"]["fired_at"]
    assert ended.status_code == 409, ended.text
    assert replayed.status_code == 200, replayed.text
    assert replayed.json() == resumed.json()
