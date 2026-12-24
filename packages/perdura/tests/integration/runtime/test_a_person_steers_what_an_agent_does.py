"""What a person decides beside the conversation, on one running Host.

The person answers requests that wait together, denies one with a note, revokes
a standing permission, hands over a secret, stops and resumes triggers from the
Dashboard and from the SDK, renames a conversation and reads the Agent's memory.
"""

from __future__ import annotations

import json
from pathlib import Path
from time import time

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider
from helpers.sandbox_killing_inference import write_runtime_overlay
from loguru import logger
from perdura.sdk import ContextId, IdempotencyKey
from returns.pipeline import is_successful

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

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

_WATCH_FOR_NOTHING = """async def look(event):
    pass

await events.subscribe(source=events.source.timer.every(1), action=look, name="door")
await me.dashboard.send("Watching.")"""

# One trigger that gets nowhere beside three that work, on the same clock.
_WATCH_FOUR = """from pathlib import Path

async def fails(event):
    raise ValueError(f"nothing at {event}")

async def counts(event):
    print("Round", event["fire_ordinal"])

async def writes(event):
    Path("rounds.txt").write_text(str(event["fire_ordinal"]))

async def posts(event):
    await me.dashboard.send("Still here.")

every = events.source.timer.every(1)
for name, action in [
    ("fails", fails), ("counts", counts), ("writes", writes), ("posts", posts)
]:
    await events.subscribe(source=every, action=action, name=name)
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program that echoes one of two fixed words after an approval.",
)
def _say(word: str) -> str:
    return (
        f"ran = await shell.external(['/bin/echo', {word!r}], justification='Say it.')\n"
        f"await me.dashboard.send('Said ' + ran['stdout'].strip() + '.')"
    )


async def test_a_person_answers_revokes_and_hands_over_a_secret(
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


@pytest.mark.xfail(
    strict=True,
    reason="An Always allow answer also grants the workspace it was given in, and "
    "revoking it in Settings leaves that grant.",
)
async def test_a_revoked_permission_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Say red", _say("red"))
            await person.write(context, "Say red")
            [card] = await person.asked(context)
            await person.approve(context, card, "always")
            await person.told(context, "Said red.")
            script.when("Say it once more", _say("red") + "\n# again")
            await person.write(context, "Say it once more")

            async def ran_again() -> bool | None:
                assert not await person.cards(context)
                return await _said(person, context) == 2 or None

            await person.until(ran_again, "a run without a request", context=context)
            standing = await _standing(person)
            assert standing
            await person.change(
                "PATCH",
                "/ui-api/v1/settings/instance",
                {"execution": {"always_allow": []}},
            )
            assert await _standing(person) == []
            script.when("And a last time", _say("red") + "\n# last")
            await person.write(context, "And a last time")

            async def asks_or_runs() -> list[Json] | None:
                waiting = await person.cards(context)
                return waiting if waiting or await _said(person, context) > 2 else None

            assert await person.until(asks_or_runs, "a request", context=context)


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


async def test_a_trigger_that_finds_nothing_pauses_until_it_is_resumed(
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
                """The trigger, paused within five firings after `after`."""

                async def paused() -> Json | None:
                    row = await _trigger(person, context, "door")
                    fired = row["fire_count"]
                    assert isinstance(fired, int) and fired <= after + 5, row
                    return row if row["status"] == "paused" else None

                return await person.until(paused, "a pause", context=context)

            script.when("Watch the door", _WATCH_FOR_NOTHING)
            await person.write(context, "Watch the door")
            await person.told(context, "Watching.")
            door = await pauses(0)
            assert door["pause_reason"] == "no_progress"
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/events/{door['event_id']}/resume",
            )
            door = await pauses(_count(door))
            script.when("Look again", _RESUME)
            await person.write(context, "Look again")
            assert await person.told(context, "Resumed: ") == "Resumed: active"
            assert _count(await pauses(_count(door))) > _count(door)


async def test_only_a_trigger_that_gets_nowhere_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that names its own time is no progress; work is, however alike."""

    store = tmp_path / "instance"
    write_runtime_overlay(store, {"execution": {"max_code_runs_without_progress": 2}})
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.workspace("Archive")
            script.when("Watch the doors", _WATCH_FOUR)
            await person.write(context, "Watch the doors")
            await person.told(context, "Watching.")

            async def paused() -> Json | None:
                row = await _trigger(person, context, "fails")
                return row if row["status"] == "paused" else None

            failing = await person.until(paused, "a pause")
            assert failing["pause_reason"] == "no_progress"

            async def worked() -> bool | None:
                rows = [
                    await _trigger(person, context, name)
                    for name in ("counts", "writes", "posts")
                ]
                assert {row["status"] for row in rows} == {"active"}, rows
                return min(map(_count, rows)) >= 6 or None

            await person.until(worked, "six firings that worked")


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


async def _standing(person: Person) -> object:
    """What Settings lists as always allowed."""

    settings = await person.view("/ui-api/v1/settings/instance")
    fields = settings["fields"]
    assert isinstance(fields, list), settings
    [field] = [row for row in fields if row["key"] == "execution.always_allow"]
    return field["effective_value"]


async def _said(person: Person, context: str) -> int:
    rows = await person.messages(context)
    return [member(row, "data").get("text") for row in rows].count("Said red.")
