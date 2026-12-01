"""A file subscription an Agent registers fires even when its notification is lost.

The watcher here arms and never delivers anything. A Task subscribes to the
entries of one directory, creates a matching file in the same Step and parks
on the subscription. Nothing but the binding's own comparison can wake it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# A match below a directory, in a directory made after the wait, is recovered
# from the kernel's own notification for that directory; it needs the watcher
# to be armed first, so test_a_file_wait_wakes_on_the_file.py proves it with the
# file arriving from outside the Host. Here the write is the Step's own.

_SUBSCRIBE_WRITE_AND_PARK = execute_python_turn(
    "Watching an inbox and writing into it.",
    """from pathlib import Path

workdir = Path(me.workspace)
compared = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    action=events.action.msg(text="the inbox changed"),
)

(workdir / "inbox").mkdir(parents=True, exist_ok=True)
(workdir / "inbox" / "hit.txt").write_text("a match\\n", encoding="utf-8")
(workdir / "inbox" / "ignored.md").write_text("not a match\\n", encoding="utf-8")

await scenario_work.wait(compared, timeout=__OBSERVATION_SECONDS__)
await suspend()""",
).replace("__OBSERVATION_SECONDS__", repr(RUNTIME_OBSERVATION_BUDGET_SECONDS))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only the fixed subscription count read, scenario Work cancellation and JSON report write; no caller code, dependency installation or launch environment is accepted.",
)
def _read_the_fires_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading how often each subscription fired.",
        """fires = {
    row["source"]["paths"][0]: row["fire_count"]
    for row in await events.list_subscriptions()
    if row["source"]["paths"][0] == "inbox/*.txt"
}
await scenario_work.cancel()
report = fires"""
        + "\n"
        + written_report_return("report", return_value=None).removesuffix("return\n"),
    )


_READ_THE_FIRES = _read_the_fires_program()

_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the report the previous Step observed.",
    "return True",
)


@pytest.mark.anyio
async def test_a_write_whose_notification_is_lost_still_fires_its_subscription_once(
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
        grounded_programs(
            _SUBSCRIBE_WRITE_AND_PARK, _READ_THE_FIRES, _RETURN_REPORT_PROGRAM
        ),
    ):
        async with open_test_http_client(store_root) as client:
            result_created = await client.contexts.create(
                ContextCreateRequest(
                    goal="watch an inbox and write into it",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("run:lost-file-notification"),
            )
            assert isinstance(result_created, Success), result_created
            result = await wait_for_context_completion(
                client, SDKContextIdentity(result_created.unwrap().context_id)
            )
            if not isinstance(result, Success):
                snapshot = await read_test_context_state(
                    store_root, ContextId(result_created.unwrap().context_id)
                )
                raise AssertionError(
                    (
                        result,
                        [(run.phase.value, repr(run.error)) for run in snapshot.runs],
                        [
                            (str(item.request.name), item.phase.value, repr(item.error))
                            for item in snapshot.operations.operations
                        ],
                        [repr(step.terminal) for step in snapshot.steps],
                    )
                )
            assert isinstance(result, Success), result
            run = result.unwrap()
            report = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="lost file notification",
                step_index=GROUNDED_WORK_PRELUDE_STEPS + 1,
            )

    assert run.status is ContextGoalStatus.RETURNED, run.error
    # One matching file was created in the compared directory, so that
    # subscription fired once although no notification arrived.
    assert report == {"inbox/*.txt": 1}


pytestmark = pytest.mark.contract_family("runtime.events")
