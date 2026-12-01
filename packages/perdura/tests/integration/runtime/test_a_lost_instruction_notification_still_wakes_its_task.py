"""A change to declared resident content is announced even when its notification is lost.

macOS FSEvents can drop a file notification under filesystem load and say
nothing about it, so a watch alone cannot be what tells a Task its
instructions changed. Here the watcher arms and never delivers anything --
the drop made deterministic -- and the Task that rewrote its own `AGENTS.md`
and parked on the announcement must still be woken by it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.http_app import open_test_http_client
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

# The write is followed by a wait for the next fire of either default watch and
# a park. The wait's deadline is only a backstop: with no announcement the
# Task wakes there, and the next Step reports the count it found.
_REWRITE_AND_PARK = execute_python_turn(
    "Rewriting the instructions this Task was given.",
    """import json
from pathlib import Path

declared = [
    row
    for row in await events.list_subscriptions()
    if "AGENTS.md" in row["source"]["paths"]
]
prepared = Path(me.workspace, "prepared-instructions")
prepared.write_text("Prefer the shortest path.\\n", encoding="utf-8")
prepared.replace(Path(me.workspace, "AGENTS.md"))

announced = " || ".join(
    "message.gist.subscription_id == " + json.dumps(row["subscription_id"])
    for row in declared
)
await scenario_work.wait(
    cel_condition='message.meta.name == "event.fired" && (' + announced + ")",
    timeout=__OBSERVATION_SECONDS__,
)
await suspend()""",
).replace("__OBSERVATION_SECONDS__", repr(RUNTIME_OBSERVATION_BUDGET_SECONDS))

_READ_THE_FIRES = execute_python_turn(
    "Reading which watch announced the change.",
    """fires = {
    row["source"]["root"]: row["fire_count"]
    for row in await events.list_subscriptions()
    if "AGENTS.md" in row["source"]["paths"]
}
await scenario_work.cancel()
report = fires""",
)

_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the report the previous Step observed.",
    """return report""",
)


@pytest.mark.anyio
async def test_a_rewrite_whose_notification_is_lost_still_wakes_its_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        LosingNativeNotifications,
    )
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        grounded_programs(_REWRITE_AND_PARK, _READ_THE_FIRES, _RETURN_REPORT_PROGRAM),
    ):
        async with open_test_http_client(store_root) as client:
            result = await client.contexts.create(
                ContextCreateRequest(
                    goal="rewrite the instructions this Task was given",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("run:lost-instruction-notification"),
            )
            assert isinstance(result, Success), result
            result = await wait_for_context_completion(
                client, SdkContextId(result.unwrap().context_id)
            )
    assert isinstance(result, Success), result
    run = result.unwrap()

    assert run.execution_status is ContextExecutionStatus.IDLE, run.execution_error
    # The Task wrote its workdir copy, so that watch announced it, once; the
    # Job-shared copy did not change.
    assert run.output == {"run_workdir": 1, "context_shared": 0}


pytestmark = pytest.mark.contract_family("runtime.events")
