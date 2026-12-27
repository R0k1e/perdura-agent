"""What a person decides beside the conversation, on one running Host.

The person answers requests that wait together, denies one with a note, hands
over a secret, stops and resumes triggers from the Dashboard and from the SDK,
renames a conversation and reads the Agent's memory.
"""

from __future__ import annotations

import json
from multiprocessing.connection import Connection
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider
from helpers.sandbox_killing_inference import write_runtime_overlay
from loguru import logger
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.events import SubscriptionId
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOutcome
from perdura.sdk import ContextId, IdempotencyKey
from returns.pipeline import is_successful

pytestmark = pytest.mark.anyio

_SECRET_VALUE = "violet-anchor-7731"  # pragma: allowlist secret

_ASK_FOR_TWO = """import asyncio

async def say(word):
    try:
        ran = await shell.external(["/bin/echo", word], justification=f"Say {word}.")
        return ran["stdout"].strip()
    except (OperationFailed, PermissionError) as error:
        return str(error)

one, two = await asyncio.gather(say("one"), say("two"))
await me.dashboard.send(f"Asked together: {one} / {two}")"""

_TAKE_A_SECRET = """given = await me.dashboard.request_secret(
    "Key of the door", body="It opens the archive.", fields=["DOOR_KEY"]
)
ran = await shell.external(
    ["/bin/sh", "-c", 'printf %s "$KEY" | wc -c'],
    env={"KEY": given["secret_refs"]["DOOR_KEY"]},
    justification="Count the characters.",
)
await me.dashboard.send(f"Given {ran['stdout'].strip()} characters.")"""

_WATCH = """async def look(event):
    print("Nothing at the door")

await events.subscribe(
    source=events.source.timer.every(1, max_fires=2), action=look, name="door"
)
await events.subscribe(source=events.source.timer.every(3600), name="hourly")
await events.subscribe(source=events.source.timer.every(86400), name="daily")
await me.dashboard.send("Watching.")"""

# One trigger that fails beside two that work, one of them finding nothing.
_WATCH_DOORS = """async def look(event):
    raise ValueError(f"the door is stuck at {event['fire_ordinal']}")

async def quiet(event):
    return "nothing new"

async def posts(event):
    await me.dashboard.send("Still here.")

for name, action in [("door", look), ("quiet", quiet), ("posts", posts)]:
    await events.subscribe(
        source=events.source.timer.every(1), action=action, name=name
    )
await me.dashboard.send("Watching.")"""

# Two triggers that a stop of the Host interrupts: one waits, one has a command run.
_WATCH_AND_CALL = """import asyncio

async def look(event):
    if event["fire_ordinal"] == 1:
        await asyncio.Event().wait()

async def call(event):
    if event["fire_ordinal"] == 1:
        await shell.spawn(["sleep", "600"], timeout=None)

for name, action in [("door", look), ("bell", call)]:
    await events.subscribe(
        source=events.source.timer.every(1), action=action, name=name
    )
await me.dashboard.send("Watching.")"""

_RESUME = """[door] = [s for s in await events.list_subscriptions() if s["name"] == "door"]
left = await me.get(door["subscription_id"]).resume()
await me.dashboard.send(f"Resumed: {left['status']}")"""

_REMEMBER = """await wiki.write(
    "memory/archive.md",
    "The archive opens with the violet key.",
    title="How the archive opens",
    description="Use when someone asks for the archive.",
    tags=["archive"],
)
await me.dashboard.send("Remembered.")"""


async def test_a_person_answers_together_and_hands_over_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    logged: list[str] = []
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            sink = logger.add(lambda line: logged.append(str(line)), level=0)
            person = Person(host)
            context = await person.personal()

            # Two requests of one program wait side by side.
            script.when("Ask for two things", _ASK_FOR_TWO)
            await person.write(context, "Ask for two things")
            waiting = await person.asked(context, 2)
            [one] = [card for card in waiting if '"one"' in _shown(card)]
            [two] = [card for card in waiting if card is not one]
            await person.approve(context, one)
            await person.approve(
                context, two, "deny", comment="Use the printer instead."
            )
            said = await person.told(context, "Asked together: one / ")
            assert "Use the printer instead." in said

            # The value of a secret is nowhere a person, a model or a log reads.
            script.when("Ask for the key", _TAKE_A_SECRET)
            await person.write(context, "Ask for the key")
            [card] = await person.asked(context)
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/channels/messages/respond-secret",
                {
                    "channel_id": card["channel"],
                    "reply_to_message_id": card["message_id"],
                    "scope": "context",
                    "answers": [{"field_key": "DOOR_KEY", "value": _SECRET_VALUE}],
                },
            )
            used = await person.allows(context, "Given ")
            assert used == f"Given {len(_SECRET_VALUE)} characters."
            await person.rests(context)
            assert _SECRET_VALUE not in json.dumps(await person.messages(context))
            assert _SECRET_VALUE not in script.asked()
            logger.remove(sink)
            assert _SECRET_VALUE not in "".join(logged)
        holding = [
            path.relative_to(store)
            for path in store.rglob("*")
            if path.is_file() and _SECRET_VALUE.encode() in path.read_bytes()
        ]
        assert {path.parts[0] for path in holding} == {"secrets"}, holding


async def test_a_person_follows_and_cancels_the_triggers_of_an_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.workspace("Archive")
            owner = ContextId(context)
            events = f"/ui-api/v1/contexts/{context}/events"
            script.when("Watch the door", _WATCH)
            await person.write(context, "Watch the door")
            await person.told(context, "Watching.")

            async def finished() -> Json | None:
                row = await _trigger(person, context, "door")
                return row if row["status"] == "exhausted" else None

            door = await person.until(finished, "two firings", context=context)
            assert door["fire_count"] == 2

            async def reported() -> bool | None:
                rows = await person.get(f"{events}/activity", event_id=door["event_id"])
                assert isinstance(rows, list) and len(rows) == 2, rows
                return {row["outcome"] for row in rows} == {"succeeded"} or None

            await person.until(reported, "two runs that ended", context=context)

            # The SDK reads the same triggers and stops one; the page stops the other.
            listed = (await host.sdk.events.list_events(owner)).unwrap()
            by_name = {event.name.root: event for event in listed.root if event.name}
            assert set(by_name) == {"door", "hourly", "daily"}
            now = time()
            schedule = (
                await host.sdk.events.list_event_schedule(
                    owner, since=now, until=now + 7200
                )
            ).unwrap()
            hourly = by_name["hourly"].event_id
            assert {item.event_id for item in schedule.root} == {hourly}
            activity = (
                await host.sdk.events.list_event_activity(
                    owner, event_id=str(door["event_id"])
                )
            ).unwrap()
            assert len(activity.root) == 2
            stopped = await host.sdk.events.cancel_event(
                owner, hourly, idempotency_key=IdempotencyKey("stop-hourly")
            )
            assert is_successful(stopped), stopped
            await person.change("POST", f"{events}/{by_name['daily'].event_id}/cancel")
            for name in ("hourly", "daily"):
                row = await _trigger(person, context, name)
                assert row["status"] == "cancelled", row

            # The conversation gets its name, the memory is there to read.
            channel = await person.channel(context)
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/channels/{channel}/rename",
                {"name": "The archive"},
            )
            [renamed] = [
                row
                for row in await person.channels(context)
                if row["channel_id"] == channel
            ]
            assert renamed["name"] == "The archive"
            script.when("Remember the archive", _REMEMBER)
            await person.write(context, "Remember the archive")
            await person.told(context, "Remembered.")
            memory = await person.view(f"/ui-api/v1/contexts/{context}/memory")
            assert "(memory/)" in str(member(memory, "section")["body"])
            concept = await person.view(
                f"/ui-api/v1/contexts/{context}/memory/concepts/memory/archive.md"
            )
            assert concept["title"] == "How the archive opens"
            assert "The archive opens with the violet key." in str(concept["content"])


async def test_only_a_trigger_that_keeps_failing_pauses_until_it_is_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    write_runtime_overlay(store, {"execution": {"max_code_runs_without_progress": 2}})
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.workspace("Archive")

            async def pauses(after: int) -> Json:
                """The trigger, paused after it fired more often than `after`."""

                async def paused() -> Json | None:
                    row = await _trigger(person, context, "door")
                    held = row["status"] == "paused" and _count(row) > after
                    return row if held else None

                return await person.until(paused, "a pause", context=context)

            script.when("Watch the door", _WATCH_DOORS)
            await person.write(context, "Watch the door")
            await person.told(context, "Watching.")
            door = await pauses(0)
            assert door["pause_reason"] == "consecutive_failures"
            # The firings run beside each other, so either may be the last to fail.
            assert "the door is stuck at " in str(door["pause_error"])
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/events/{door['event_id']}/resume",
            )
            door = await pauses(_count(door))
            script.when("Look again", _RESUME)
            await person.write(context, "Look again")
            assert await person.told(context, "Resumed: ") == "Resumed: active"
            await pauses(_count(door))

            async def worked() -> bool | None:
                rows = [
                    await _trigger(person, context, name) for name in ("quiet", "posts")
                ]
                assert {row["status"] for row in rows} == {"active"}, rows
                return min(map(_count, rows)) >= 10 or None

            await person.until(worked, "ten firings that worked", context=context)
        assert "subscription_paused" in script.asked()


async def _both_interrupted(host: LaneHost) -> str:
    """Set both triggers up; return their Context once both of them run."""

    person = Person(host)
    context = await person.workspace("Archive")
    await person.write(context, "Watch the door")
    await person.told(context, "Watching.")
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=_both_run,
        what="both triggers to run",
    )
    return context


def _host_until_both_run(root: Path, connection: Connection, _cut: str) -> None:
    async def run() -> None:
        async with open_lane_host(root) as host:
            hold_host_at_cut(connection, (await _both_interrupted(host)).encode())

    anyio.run(run)


async def test_an_orderly_host_stop_pauses_no_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    # One failure would pause: the stop counts as none.
    write_runtime_overlay(store, {"execution": {"max_code_runs_without_progress": 1}})
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        script.when("Watch the door", _WATCH_AND_CALL)
        async with open_lane_host(store) as host:
            context = await _both_interrupted(host)
        async with open_lane_host(store) as host:
            person = Person(host)
            for name in ("door", "bell"):
                await _goes_on(person, context, name)

            async def read() -> bool | None:
                return (
                    "The Host stopped while this CodeRun ran" in script.asked() or None
                )

            await person.until(read, "the Agent to read the stop")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the Context",
            )
            stopped = {
                item.claim.code_run_id: item
                for item in state.code_run_ends
                if item.stopped_by_host
            }
            first = _first_firings(state)
            assert len(first) == 2 and first <= stopped.keys()
            assert any(stopped[name].operations for name in first)


async def test_a_killed_host_pauses_the_trigger_whose_command_has_no_known_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        script.when("Watch the door", _WATCH_AND_CALL)
        context = (await kill_host_at_cut(_host_until_both_run, store, "")).decode()
        killed_at = time()
        async with open_lane_host(store) as host:
            person = Person(host)

            async def paused() -> Json | None:
                row = await _trigger(person, context, "bell")
                return row if row["status"] == "paused" else None

            # The new Host answers while it still judges what the last one left.
            bell = await person.until(paused, "a pause of bell", context=context)
            assert bell["pause_reason"] == "outcome_unknown"
            await _goes_on(person, context, "door")
            assert await _trigger(person, context, "bell") == bell
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the Context",
            )
            # Firings may overlap, so a later one may have run beside the lost
            # one before the kill. The new Host ran none.
            lost, *beside = (
                run
                for run in state.code_runs
                if str(run.subscription_id) == bell["event_id"]
            )
            ended = state.code_run_end(lost.code_run_id)
            assert ended is not None
            assert ended.outcome is CodeRunOutcome.INTERRUPTED
            assert all(run.submitted_at < killed_at for run in beside), beside


async def _goes_on(person: Person, context: str, name: str) -> None:
    """The trigger stays active and fires twice more from here."""

    before = _count(await _trigger(person, context, name))

    async def fired() -> bool | None:
        row = await _trigger(person, context, name)
        assert row["status"] == "active", row
        return _count(row) >= before + 2 or None

    await person.until(fired, f"later firings of {name}", context=context)


def _first_firings(state: ContextView) -> set[CodeRunId]:
    """The CodeRun of the first firing of each subscription."""

    first: dict[SubscriptionId, CodeRunId] = {}
    for run in state.code_runs:
        if run.subscription_id is not None:
            first.setdefault(run.subscription_id, run.code_run_id)
    return set(first.values())


def _both_run(state: ContextView) -> bool:
    """The setup code ended, and both first firings run: one waits, one has a command.

    Later firings may run beside them: a slow machine takes longer for one than
    the second between two. Any other executing call can be the setup code's
    own, seen before that firing asked for anything.
    """

    running = {claim.code_run_id for claim in state.running_code}
    first = _first_firings(state)
    return (
        all(
            state.code_run_end(run.code_run_id) is not None
            for run in state.code_runs
            if run.subscription_id is None
        )
        and len(first) == 2
        and first <= running
        and any(
            str(operation.request.name) == "shell.spawn"
            and operation.phase is OperationPhase.EXECUTING
            for operation in state.open_operations
        )
    )


def _shown(card: Json) -> str:
    return json.dumps(member(card, "data")).replace("\\", "")


def _count(trigger: Json) -> int:
    fired = trigger["fire_count"]
    assert isinstance(fired, int)
    return fired


async def _trigger(person: Person, context: str, name: str) -> Json:
    rows = await person.rows(f"/ui-api/v1/contexts/{context}/events")
    [row] = [row for row in rows if row["name"] == name]
    return row
