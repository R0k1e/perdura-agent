"""A file subscription an Agent registers fires even when its notification is lost.

The watcher here arms and never delivers anything. A Task subscribes to the
entries of one directory, creates a matching file in the same CodeRun and goes
idle. Nothing but the binding's own comparison can wake it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.losing_watcher import LosingNativeNotifications
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.events import FileEventSource
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

# A match below a directory, in a directory made after the wait, is recovered
# from the kernel's own notification for that directory; it needs the watcher
# to be armed first, so test_a_file_wait_wakes_on_the_file.py proves it with the
# file arriving from outside the Host. Here the write is the CodeRun's own.

_SUBSCRIBE_WRITE_AND_PARK = code_tool_turn(
    "Watching an inbox and writing into it.",
    """from pathlib import Path

workdir = Path(me.workspace)
compared = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
)

(workdir / "inbox").mkdir(parents=True, exist_ok=True)
(workdir / "inbox" / "hit.txt").write_text("a match\\n", encoding="utf-8")
(workdir / "inbox" / "ignored.md").write_text("not a match\\n", encoding="utf-8")""",
)


_READ_THE_FIRES = code_tool_turn(
    "Reading how often each subscription fired.",
    """fires = {
    row["source"]["paths"][0]: row["fire_count"]
    for row in await events.list_subscriptions()
    if row["source"]["paths"][0] == "inbox/*.txt"
}
fires""",
)


@pytest.mark.anyio
async def test_a_write_whose_notification_is_lost_still_fires_its_subscription_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    monkeypatch.setattr(
        "perdura.infra.runtime.event_source_binding.NativeNotifications",
        LosingNativeNotifications,
    )
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_SUBSCRIBE_WRITE_AND_PARK, "Watching.", _READ_THE_FIRES, "Count recorded."),
    ) as inference:
        async with open_lane_host(store_root) as host:
            result_created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="watch an inbox and write into it",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("run:lost-file-notification"),
            )
            assert isinstance(result_created, Success), result_created
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(result_created.unwrap().context_id),
                predicate=lambda state: inference.unserved_turns == 0
                and any(
                    item.text == "Count recorded." for item in state.code_runs.notes
                )
                and run_outcome(state).status is not RunOutcomeStatus.PENDING,
                what="the lost file notification to wake the Agent and its count to settle",
            )
            (watch,) = [
                record
                for record in snapshot.events.subscriptions
                if isinstance(record.subscription.source, FileEventSource)
                and record.subscription.source.paths == ("inbox/*.txt",)
            ]
            assert watch.fire_count == 1 and watch.last_fired_message_id is not None
            latest = max(
                snapshot.code_runs.admissions, key=lambda item: float(item.admitted_at)
            )
            assert latest.origin.input_message_id == watch.last_fired_message_id
            run = run_outcome(snapshot)

    assert run.status is RunOutcomeStatus.RETURNED, run.error
    # One matching file was created in the compared directory, so that
    # subscription fired once although no notification arrived.
    assert run.output == {"inbox/*.txt": 1}


pytestmark = pytest.mark.contract_family("runtime.events")
