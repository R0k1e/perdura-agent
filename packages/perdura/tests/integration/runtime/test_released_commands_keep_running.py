"""A command a released build ran on a timer keeps running after the upgrade.

Each store is one a v0.1.4 Host left with an Agent's timer subscription whose
`spawn` action runs `bash -c 'echo x >> marks.txt'` (the paused one runs a
command that fails with its run count). After the upgrade the same command
runs at each firing, once; a used-up or cancelled one never runs; a paused one
stays paused until it is resumed; a firing v0.1.4 selected while its Context
was paused runs once when the Context is resumed. Its Event pages still say
how each earlier firing's command ended, which firings ran none, and why a
paused one stopped. The Agent is told of the last firing's command, however it
ended. An end v0.1.4 had given to no Run yet is answered once.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.held_schedule_clock import HeldScheduleClock
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.person_at_the_host import Person
from helpers.queued_inference import scripted_inference
from helpers.tool_sandbox_lane_support import json_object
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    SubscriptionId,
)
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
    rewrite_record,
)
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunRecord, InferencePhase
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.permissions import current_allow_once
from perdura.kernel.context.rows import INPUT
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.kernel.inbox.said_rows import what_input_says
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_commands_1"
_WITHOUT_A_RUN = _RELEASED.parent / "released_command_ends_1"


def _released(
    tmp_path: Path, scenario: str, stores: Path = _RELEASED
) -> tuple[Path, str]:
    root = tmp_path / "instance"
    shutil.copytree(stores / scenario / "instance", root)
    identities = json.loads((stores / scenario / "identities.json").read_text())
    return root, str(identities["context_id"])


def _command(view: ContextView) -> EventSubscriptionRecord:
    (record,) = [
        record
        for record in view.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]
    return record


def _runs(view: ContextView) -> list[CodeRunRecord]:
    """The firings whose code ran to its end."""

    subscription_id = _command(view).subscription.subscription_id
    return [
        run
        for run in view.code_runs
        if run.subscription_id == subscription_id and run.settled_message_id is not None
    ]


def _all_ran(view: ContextView) -> bool:
    return (
        not view.pending_firings and not view.open_code_runs and not view.running_code
    )


def _marks(root: Path, name: str = "marks.txt") -> list[str]:
    files = list(root.rglob(name))
    assert len(files) <= 1, files
    return files[0].read_text().splitlines() if files else []


async def _reached(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _run_next_command(
    host: LaneHost, context_id: str, clock: HeldScheduleClock, previous: ContextView
) -> ContextView:
    """Advance one regular tick only after the previous command has settled."""

    due = _command(previous).waits_until
    assert due is not None
    count = len(_runs(previous)) + 1
    clock.move_to(due)
    return await _reached(
        host,
        context_id,
        lambda view: len(_runs(view)) == count and _all_ran(view),
        f"command {count} to settle",
    )


async def _shown(
    host: LaneHost, context_id: str, subscription_id: str
) -> tuple[dict[str, object], list[tuple[object, ...]]]:
    """The subscription's row, and each firing's (kind, ran, outcome, error)."""

    events = await host.http.get(f"/ui-api/v1/contexts/{context_id}/events")
    assert events.status_code == 200, events.text
    (listed,) = [row for row in events.json() if row["event_id"] == subscription_id]
    activity = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/events/activity",
        params={"event_id": subscription_id},
    )
    assert activity.status_code == 200, activity.text
    return listed, [
        (row["kind"],)
        if row["kind"] == "source_rejected"
        else (
            row["kind"],
            row["execution"]["kind"],
            row["outcome"],
            row["execution"].get("error"),
        )
        for row in reversed(activity.json())
    ]


_RAN = ("fired", "code", "succeeded", None)
_WAITS = ("fired", "code", None, None)
_SKIPPED = ("source_rejected",)


@pytest.mark.parametrize(
    ("scenario", "firings", "released_runs"),
    [
        ("used_up_command", [_RAN] * 2, 2),
        ("cancelled_command", [_RAN] * 3, 2),
        ("pending_command", [_RAN, _WAITS], 1),
    ],
)
async def test_each_earlier_firing_says_how_its_command_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    firings: list[tuple[object, ...]],
    released_runs: int,
) -> None:
    root, context_id = _released(tmp_path, scenario)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4):
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, lambda view: bool(view.subscriptions), "the upgrade"
            )
            subscription_id = str(_command(opened).subscription.subscription_id)
            listed, shown = await _shown(host, context_id, subscription_id)
    assert shown[: len(firings)] == firings
    # An active command's time may come while the Host is open; it waits too.
    due = shown[len(firings) :]
    active = _command(opened).status is EventSubscriptionStatus.ACTIVE
    assert due == ([_WAITS] * len(due) if active else [])
    # What an earlier firing states wakes no Agent: every Run is a released one.
    assert len(opened.inferences) == released_runs
    assert listed["pause_error"] is None


async def test_a_paused_command_says_which_failures_paused_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context_id = _released(tmp_path, "paused_trigger")
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4):
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, parked, "the upgraded Context to open and idle"
            )
            subscription_id = str(_command(opened).subscription.subscription_id)
            listed, shown = await _shown(host, context_id, subscription_id)
            activity = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/activity",
                params={"filter": "events"},
            )
            assert activity.status_code == 200, activity.text
            firings = [
                row for row in activity.json()["items"] if row["kind"] == "event_fired"
            ]
            assert (
                firings and firings[0]["command_summary"] == listed["command_summary"]
            )
    ran = [firing for firing in shown if firing != _SKIPPED]
    assert ran == [
        ("fired", "code", "failed", f"The command exited with {code}")
        for code in (1, 2, 3)
    ]
    # v0.1.4 ran one command at a time, so the other firings ran none.
    assert len(shown) == _command(opened).fire_count == 15
    assert listed["status"] == "paused"
    assert listed["pause_reason"] == "consecutive_failures"
    assert listed["pause_error"] == "The command exited with 3"
    summary = listed["command_summary"]
    assert isinstance(summary, dict)
    assert summary["attempts"] == 3
    assert summary["skipped"] == 12
    assert summary["exit_code"] == 3
    assert summary["status"] == "failed"
    fired_at, last = summary["fired_at"], listed["last_fired_at"]
    assert isinstance(fired_at, float) and isinstance(last, float)
    assert fired_at <= last
    duration = summary["duration_ms"]
    assert isinstance(duration, float) and duration > 0
    # No CodeRun is made up for them, so none counts toward the next pause.
    assert not _runs(opened)
    assert len(opened.inferences) == 3


@pytest.mark.parametrize("scenario", ["paused_trigger", "used_up_command"])
async def test_a_released_run_keeps_its_record_when_messages_join_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """A released Run that goes on takes what a person says before it asks a model.

    One message comes while its prompt is built, and another while the prompt
    with the first one is.
    """

    root, context_id = _released(tmp_path, scenario)
    unsaid = ["And the taxes?", "And the rent?"]
    said: list[str] = []
    found: list[ContextView] = []
    gather = ContextInferenceFacts.__call__
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:

            async def gather_and_hear(
                self: ContextInferenceFacts, asked_in: ContextId, *args, **kwargs
            ) -> InferenceFacts:
                facts = await gather(self, asked_in, *args, **kwargs)
                if str(asked_in) == context_id and unsaid:
                    found.append(
                        await view_context(
                            host_server_state(host.app).services.runtime, asked_in
                        )
                    )
                    said.append(
                        await post_directed_message(host, context_id, unsaid.pop(0))
                    )
                return facts

            monkeypatch.setattr(ContextInferenceFacts, "__call__", gather_and_hear)
            rested = await _reached(
                host,
                context_id,
                lambda view: len(said) == 2 and parked(view),
                "the released Run to answer both messages",
            )
        assert inference.request_count == 1
    before, after = found[0].inferences[-1], rested.inferences[-1]
    assert before.origin.run_id is not None
    assert after.origin == before.origin.model_copy(
        update={"input_message_id": said[0]}
    )
    assert set(after.additional_input_ids) == {
        before.origin.input_message_id,
        *before.additional_input_ids,
        said[1],
    }
    # The first message leads the Run now, with its own time and request flags.
    assert {
        name
        for name in type(before).model_fields
        if getattr(after, name) != getattr(before, name)
    } <= {
        "origin",
        "request_message_id",
        "communication_origin",
        "additional_input_ids",
        "admitted_at",
        "configuration_ref",
        "request_flags",
        "lifecycle",
    }


async def test_a_successful_command_asks_once_for_its_refused_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context = _released(tmp_path, "live_command")
    path = "/ledger/report"
    command = ["bash", "-c", "echo x >> /ledger/report; exit 0"]
    partition = "context.event_subscription"
    with (
        closing(sqlite3.connect(context_store_path(root, ContextId(context)))) as db,
        db,
    ):
        for row in released_records(db, partition):
            data = row.fields
            sub = json_object(data["subscription"], context="subscription")
            if sub["origin"] == "agent":
                action = json_object(sub["action"], context="action")
                call = json_object(action["call"], context="call")
                call["command"] = command
                action["call"] = call
                sub["action"] = action
                data["subscription"] = sub
                rewrite_record(db, partition, row.key, data)

    # The shell stand-in reports the refusal for a virtual file. No command
    # writes outside the test directory, even on a Host without confinement.
    spawn = PersistentShell.spawn_with_env
    writes: list[bool] = []

    async def run(shell, argv, timeout, **kwargs):
        if list(argv) == command:
            allowed = any(entry.target == path for entry in current_allow_once())
            writes.append(allowed)
            argv = (
                ("true",)
                if allowed
                else (
                    "bash",
                    "-c",
                    "echo 'bash: /ledger/report: Permission denied' >&2; exit 0",
                )
            )
        return await spawn(shell, argv, timeout, **kwargs)

    monkeypatch.setattr(PersistentShell, "spawn_with_env", run)
    async with (
        scripted_inference(root, monkeypatch, ["Seen."] * 5),
        open_lane_host(root) as host,
    ):
        first = await _reached(
            host, context, lambda view: bool(_runs(view)), "the first command to end"
        )
        assert writes == [False]
        assert first.code_run_ends[-1].outcome.value == "succeeded", (
            first.code_run_ends[-1].detail
        )
        cards = [
            message
            for message in first.messages
            if isinstance(message.content, InteractionRequestContent)
            and message.content.subscription_id
            == _command(first).subscription.subscription_id
        ]
        assert len(cards) == 1
        person = Person(host)
        await person.approve(context, (await person.asked(context))[0])
        final = await _reached(
            host,
            context,
            lambda view: len(_runs(view)) == 2,
            "the second command to end",
        )
        assert writes == [False, True]
        assert not await person.cards(context)
        assert final.code_run_ends[-1].outcome.value == "succeeded"


async def test_a_live_command_runs_once_at_each_of_its_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context_id = _released(tmp_path, "live_command")
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            done = await _reached(
                host,
                context_id,
                lambda view: _command(view).status is EventSubscriptionStatus.EXHAUSTED
                and _all_ran(view)
                and len(view.inferences) == 3
                and parked(view),
                "the command to use its last firing and the Agent to answer",
            )
        # The Agent is told once of the times that passed while the Host was
        # stopped, and, as v0.1.4 told it, that the last command ended the
        # subscription. The firing before that asks it nothing.
        assert inference.request_count == 2
        missed, last = native_current_inputs(inference)
    record = _command(done)
    subscription_id = str(record.subscription.subscription_id)
    assert json_object(missed["input"], context="input")["kind"] == "event.timer_missed"
    assert last["outcome"] == "succeeded"
    assert last["subscription_ended"] is True
    assert last["subscription_id"] == subscription_id
    # v0.1.4 ran the first of three firings; the upgrade ran the other two.
    assert record.fire_count == 3
    assert record.subscription.name == "Mark the ledger"
    assert len(_runs(done)) == 2
    assert _marks(root) == ["x", "x"]


@pytest.mark.parametrize(
    ("scenario", "status", "requests"),
    [
        # A Run was admitted for the last command's end and had not started.
        ("used_up_command", EventSubscriptionStatus.EXHAUSTED, 1),
        ("cancelled_command", EventSubscriptionStatus.CANCELLED, 0),
    ],
)
async def test_a_finished_command_never_runs_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    status: EventSubscriptionStatus,
    requests: int,
) -> None:
    root, context_id = _released(tmp_path, scenario)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, parked, "the upgraded Context to open and idle"
            )
        assert inference.request_count == requests
    record = _command(opened)
    assert record.status is status
    subscription_id = record.subscription.subscription_id
    assert not [
        schedule
        for schedule in opened.waiting_timers
        if schedule.subscription.subscription_id == subscription_id
    ]
    assert _all_ran(opened)
    assert not _runs(opened)
    assert _marks(root) == []


@pytest.mark.parametrize(
    ("scenario", "exit_codes"),
    [("used_up_command", [0]), ("paused_trigger", [2, 3])],
)
async def test_the_agent_answers_the_command_ends_it_was_given_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    exit_codes: list[int],
) -> None:
    """The Run the Host left queued answers every command end assigned to it."""

    root, context_id = _released(tmp_path, scenario)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, parked, "the queued Run to answer"
            )
        assert inference.request_count == 1
        async with open_lane_host(root) as host:
            again = await _reached(
                host, context_id, parked, "the Context to open again and idle"
            )
        assert inference.request_count == 1
    answered = opened.inferences[-1]
    assert answered.lifecycle is not None
    assert answered.lifecycle.phase is InferencePhase.SUCCEEDED
    told = [
        opened.ask(lambda rows, key=str(input_id): rows.get(INPUT, key))
        for input_id in (
            answered.origin.input_message_id,
            *answered.additional_input_ids,
        )
    ]
    ends = [
        json_object(
            opened.ask(lambda rows, entry=entry: what_input_says(rows, entry)).body,
            context="command end",
        )["result"]
        for entry in told
        if entry is not None and entry.ended
    ]
    assert [
        json_object(end, context="result")["value"]["exit_code"] for end in ends
    ] == exit_codes
    assert len(again.inferences) == len(opened.inferences)


def _answered(view: ContextView) -> list[object]:
    """The message id of each command end an Inference that succeeded was given."""

    return [
        input_id
        for inference in view.inferences
        if inference.lifecycle is not None
        and inference.lifecycle.phase is InferencePhase.SUCCEEDED
        for input_id in (
            inference.origin.input_message_id,
            *inference.additional_input_ids,
        )
        if (entry := view.ask(lambda rows, key=str(input_id): rows.get(INPUT, key)))
        is not None
        and entry.name in CALL_END_MESSAGE_NAMES
    ]


@pytest.mark.parametrize("scenario", ["ended_before_its_run", "ended_for_a_failed_run"])
async def test_the_agent_answers_a_command_end_no_run_had_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    root, context_id = _released(tmp_path, scenario, _WITHOUT_A_RUN)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            opened = await _reached(
                host,
                context_id,
                lambda view: parked(view) and bool(_answered(view)),
                "the Agent to answer the command's end",
            )
        assert inference.request_count == 1
        async with open_lane_host(root) as host:
            again = await _reached(
                host, context_id, parked, "the Context to open again and idle"
            )
        assert inference.request_count == 1
    assert len(_answered(opened)) == 1
    assert _answered(again) == _answered(opened)


async def test_a_command_end_waits_until_its_paused_context_is_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context_id = _released(tmp_path, "ended_while_paused", _WITHOUT_A_RUN)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, lambda view: view.record.paused, "the pause to hold"
            )
            assert not _answered(opened)
            assert inference.request_count == 0
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}:resume",
                json={"expected_revision": opened.record.control_revision},
                headers=headers("resume-context", "resume-context"),
            )
            assert resumed.status_code == 200, resumed.text
            told = await _reached(
                host,
                context_id,
                lambda view: parked(view) and bool(_answered(view)),
                "the Agent to answer the command's end",
            )
        assert inference.request_count == 1
        async with open_lane_host(root) as host:
            again = await _reached(
                host, context_id, parked, "the Context to open again and idle"
            )
        assert inference.request_count == 1
    assert len(_answered(told)) == 1
    assert _answered(again) == _answered(told)


async def test_a_paused_command_stays_paused_until_it_is_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context_id = _released(tmp_path, "paused_trigger")
    clock = HeldScheduleClock(monkeypatch)
    async with scripted_inference(root, monkeypatch, ["Seen."] * 8):
        async with open_lane_host(root) as host:
            opened = await _reached(
                host, context_id, parked, "the upgraded Context to open and idle"
            )
            record = _command(opened)
            assert record.status is EventSubscriptionStatus.PAUSED
            assert record.hold is not None
            assert not opened.waiting_timers
            subscription_id = SubscriptionId(record.subscription.subscription_id)
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/events/{subscription_id}/resume",
                headers=headers("resume-command", "resume-command"),
            )
            assert resumed.status_code == 200, resumed.text
            ran = await _reached(
                host,
                context_id,
                lambda view: _command(view).status is EventSubscriptionStatus.ACTIVE,
                "the command to resume",
            )
            for _ in range(3):
                ran = await _run_next_command(host, context_id, clock, ran)
    assert _command(ran).status is EventSubscriptionStatus.PAUSED
    assert len(_runs(ran)) == 3, [
        (end.progress.streak if end.progress else None, end.progress_limited)
        for end in ran.code_run_ends
    ]
    (count,) = _marks(root, "runs.txt")
    assert int(count) == 3


async def test_a_firing_selected_while_paused_runs_once_after_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, context_id = _released(tmp_path, "pending_command")
    clock = HeldScheduleClock(monkeypatch)
    # The resume also lets the paused Task answer once.
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4):
        async with open_lane_host(root) as host:
            opened = await _reached(
                host,
                context_id,
                lambda view: view.record.paused and bool(view.pending_firings),
                "the upgraded Context to open paused",
            )
            (waiting,) = opened.pending_firings
            assert (
                waiting.subscription_id == _command(opened).subscription.subscription_id
            )
            assert _command(opened).fire_count == 2
            assert not _runs(opened)
            shown = await host.http.get(f"/ui-api/v1/contexts/{context_id}/state")
            assert shown.status_code == 200, shown.text
            resumed = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}:resume",
                json={"expected_revision": shown.json()["control_revision"]},
                headers=headers("resume-context", "resume-context"),
            )
            assert resumed.status_code == 200, resumed.text
            done = await _reached(
                host,
                context_id,
                lambda view: len(_runs(view)) == 1 and _all_ran(view),
                "the selected firing to settle",
            )
            for _ in range(3):
                done = await _run_next_command(host, context_id, clock, done)
            assert _command(done).status is EventSubscriptionStatus.EXHAUSTED
            _, shown = await _shown(
                host, context_id, str(_command(done).subscription.subscription_id)
            )
    # One firing v0.1.4 ran, the one it had selected, and the three after.
    assert shown == [_RAN] * 5
    # The selected firing ran once, then the three firings left.
    assert _command(done).fire_count == 5
    assert len(_runs(done)) == 4
    assert _marks(root) == ["x"] * 4
