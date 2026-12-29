"""A subscription whose own row is damaged fires nothing; the others go on.

A real Host runs three timers and a file watch of one Agent. The rows of two
timers are damaged while it runs. The Agent hears of each once, also over a
restart. It removes one and subscribes again; the person removes the other.
"""

import json
from pathlib import Path

import pytest
from helpers.damaged_rows import damaged_rows
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person
from helpers.queued_inference import configure_local_provider
from perdura.kernel.context.rows import SUBSCRIPTION
from pydantic import TypeAdapter

pytestmark = pytest.mark.anyio

_WATCH = """async def look(event):
    return "nothing"

await events.subscribe(
    source=events.source.file.watch(["*.txt"], changes=["created"]),
    action=look,
    name="folder",
)
# The newest is one of the damaged.
for name in ("bell", "door", "gate"):
    await events.subscribe(
        source=events.source.timer.every(1), action=look, name=name
    )
await me.dashboard.send("Watching in " + str(me.workspace))"""

_RING = """async def look(event):
    return "nothing"

await events.subscribe(source=events.source.timer.every(8), action=look, name="bell")
await me.dashboard.send("Rings")"""

_REPLACE = """rows = await events.list_subscriptions()
damaged = [row["subscription_id"] for row in rows if "name" not in row]
assert all(row["unreadable"] for row in rows if "name" not in row)
handle = me.get({door!r})
assert handle.subscription_id in damaged
try:
    await handle.resume()
    refused = False
except Exception:
    refused = True
await handle.unsubscribe()

async def look(event):
    return "nothing"

await events.subscribe(
    source=events.source.timer.every(1), action=look, name="new door"
)
await me.dashboard.send(f"Replaced: {{len(damaged)}} {{refused}}")"""


async def _tellings(person: Person, context: str, *keys: str) -> list[int]:
    """How many CodeRuns told of each of these rows: one fails with its name."""

    page = await person.view(f"/ui-api/v1/contexts/{context}/code-runs", limit=500)
    failed = [
        json.dumps(run["error"])
        for run in TypeAdapter(list[Json]).validate_python(page["items"])
        if run["status"] == "failed"
    ]
    return [sum(key in error for error in failed) for key in keys]


async def test_the_other_triggers_and_the_agent_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        async with open_lane_host(root) as host:
            person = Person(host)
            context = await person.workspace("Archive")
            events = f"/ui-api/v1/contexts/{context}/events"
            script.when("Watch", _WATCH)
            await person.write(context, "Watch everything")
            told = await person.told(context, "Watching in ")
            folder = Path(told.removeprefix("Watching in "))
            original = await person.rows(events)
            (watch,) = (row for row in original if row["origin"] == "runtime")
            assert watch["source"]["paths"] == ["AGENTS.md"]
            ids = {
                str(row["name"]): str(row["event_id"])
                for row in original
                if row["origin"] == "agent"
            }
            await _fires(host, events, "bell", context)

        harmed = (ids["door"], ids["gate"])
        async with damaged_rows(root, context, SUBSCRIPTION.name, keys=harmed):
            for _start in range(2):
                async with open_lane_host(root) as host:
                    person = Person(host)

                    async def heard(person: Person = person) -> bool | None:
                        counts = await _tellings(person, context, *harmed)
                        # Nobody wrote to the Agent, so the failure itself woke it.
                        asked = script.asked()
                        woken = all(
                            f"subscription:unreadable:{k}" in asked for k in harmed
                        )
                        return (all(counts) and woken) or None

                    await person.until(heard, "both damages told", context=None)
                    await _fires(host, events, "bell", context)
                    listed = {row["event_id"]: row for row in await person.rows(events)}
                    assert listed.keys() == {
                        ids["bell"],
                        ids["folder"],
                        watch["event_id"],
                    }
                    retained = listed[watch["event_id"]]
                    assert retained["origin"] == "runtime"
                    assert retained["source"] == watch["source"]
                    assert retained["status"] == "active"
                    marked = await person.rows(f"{events}/unreadable")
                    assert {row["event_id"] for row in marked} == set(harmed)
                    before = await _count(person, events, "folder")
                    (folder / f"new-{_start}.txt").write_text("new")

                    await _fires(host, events, "folder", context, more=1, since=before)
                    assert await _tellings(person, context, *harmed) == [1, 1]
                    assert await _shown_as_damage(person, context) == {
                        (SUBSCRIPTION.name, key) for key in harmed
                    }

            async with open_lane_host(root) as host:
                person = Person(host)
                script.when("Replace the door", _REPLACE.format(door=ids["door"]))
                await person.write(context, "Replace the door")
                assert await person.told(context, "Replaced: ") == "Replaced: 2 True"
                await _fires(host, events, "new door", context)

                gate = f"{events}/{ids['gate']}"
                refused = await person.send("POST", f"{gate}/resume")
                assert refused.status_code == 409, refused.text
                key = {"X-Request-ID": "remove", "Idempotency-Key": "remove"}
                for _attempt in range(2):
                    ended = await host.http.post(f"{gate}/cancel", headers=key)
                    assert ended.status_code == 200, ended.text
                assert await person.rows(f"{events}/unreadable") == []
                assert (
                    await person.view(
                        f"/ui-api/v1/contexts/{context}/activity", filter="all"
                    )
                )["items"]
                await _fires(host, events, "bell", context)
                assert await _tellings(person, context, *harmed) == [1, 1]


async def _shown_as_damage(person: Person, context: str) -> set[tuple[str, str]]:
    """The records the activity calls damaged, none of them counted as failed code."""

    told = await person.damage_told(context)
    page = await person.view(f"/ui-api/v1/contexts/{context}/code-runs", limit=500)
    runs = TypeAdapter(list[Json]).validate_python(page["items"])
    # Code that a stop of the Host interrupted counts as failed.
    ended = [run for run in runs if run["status"] in {"failed", "interrupted"}]
    figures = await person.view(f"/ui-api/v1/contexts/{context}/observability")
    assert figures["failed_code_run_count"] == len(ended) - len(told)
    return told


async def _row(person: Person, events: str, name: str) -> Json | None:
    rows = await person.rows(events)
    return next((row for row in rows if row["name"] == name), None)


async def _count(person: Person, events: str, name: str) -> int:
    row = await _row(person, events, name)
    return 0 if row is None else int(str(row["fire_count"]))


async def _fires(
    host: LaneHost,
    events: str,
    name: str,
    context: str,
    *,
    more: int = 2,
    since: int | None = None,
) -> None:
    """This trigger fires so many times more from now, or from this count."""

    person = Person(host)
    before = await _count(person, events, name) if since is None else since

    async def fired() -> bool | None:
        return await _count(person, events, name) >= before + more or None

    await person.until(fired, f"{name} to fire in {context}")


async def test_a_timer_damaged_while_it_waits_is_told_when_it_is_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing else is written, so only its own time can bring the look."""

    root = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        async with open_lane_host(root) as host:
            person = Person(host)
            context = await person.workspace("Archive")
            events = f"/ui-api/v1/contexts/{context}/events"
            script.when("Ring", _RING)
            await person.write(context, "Ring")
            await person.told(context, "Rings")
            await _fires(host, events, "bell", context)
            bell = str((await _row(person, events, "bell") or {})["event_id"])
            async with damaged_rows(root, context, SUBSCRIPTION.name, keys=(bell,)):

                async def heard() -> bool | None:
                    return await _tellings(person, context, bell) == [1] or None

                await person.until(heard, "the damage told", context=None)
