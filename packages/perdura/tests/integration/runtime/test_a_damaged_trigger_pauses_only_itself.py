"""A trigger that needs a damaged record pauses with the reason; the others go on.

A real Host runs two timers of one Agent. The function of one is damaged while
the Host runs, and then a firing of it that waits. The person repairs and resumes.
"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from helpers.damaged_rows import damaged_as_its_code_is_submitted, damaged_rows
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.rows import EVENT_ACTION, EVENT_OCCURRENCE
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_WATCH = """async def door(event):
    return "nothing at the door"

async def bell(event):
    return "nothing at the bell"

for name, action in [("door", door), ("bell", bell)]:
    await events.subscribe(
        source=events.source.timer.every(1), action=action, name=name
    )
await me.dashboard.send("Watching.")"""

_LIST = """said = {
    row["name"]: "unreadable" in row for row in await events.list_subscriptions()
}
await me.dashboard.send(f"Damaged: {said['door']} {said['bell']}")"""


@pytest.fixture
def warned() -> Iterator[list[str]]:
    said: list[str] = []
    sink = logger.add(said.append, level="WARNING", format="{message}")
    yield said
    logger.remove(sink)


def _stored(root: Path, context: str, kind: str) -> dict[str, Json]:
    """The rows of a kind as they are stored, by key, in the order they were put."""

    store = context_store_path(root, ContextId(context))
    with closing(
        sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    ) as connection:
        return {
            key: json.loads(body)
            for key, body in connection.execute(
                "SELECT key, body FROM object WHERE kind = ? ORDER BY number", (kind,)
            )
        }


async def test_a_damaged_function_and_a_damaged_firing_pause_their_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str]
) -> None:
    root = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        async with open_lane_host(root) as host:
            person = Person(host, may_fail="door")
            context = await person.workspace("Archive")
            events = f"/ui-api/v1/contexts/{context}/events"

            async def trigger(name: str) -> Json:
                rows = await person.rows(events)
                [row] = [row for row in rows if row["name"] == name]
                return row

            async def bell_fires(more: int) -> None:
                before = int(str((await trigger("bell"))["fire_count"]))

                async def fired() -> bool | None:
                    row = await trigger("bell")
                    assert row["status"] == "active", row
                    return int(str(row["fire_count"])) >= before + more or None

                await person.until(fired, "the other trigger to fire", context=context)

            async def pauses(key: str) -> Json:
                """The door, paused, once the Agent and the page name the record."""

                async def paused() -> Json | None:
                    row = await trigger("door")
                    named = key in str(row["pause_error"])
                    return row if row["status"] == "paused" and named else None

                row = await person.until(paused, "a pause", context=context)
                assert row["pause_reason"] == "record_unreadable"
                return row

            def named(key: str) -> int:
                return sum(key in said for said in warned)

            async def resume(event_id: object) -> None:
                await person.change("POST", f"{events}/{event_id}/resume")

            script.when("Watch the door", _WATCH)
            await person.write(context, "Watch the door")
            await person.told(context, "Watching.")
            await bell_fires(1)
            [function] = [
                key
                for key, row in _stored(root, context, EVENT_ACTION.name).items()
                if row["name"] == "door"
            ]

            async with damaged_rows(root, context, EVENT_ACTION.name, keys=(function,)):
                door = await pauses(function)
                assert door["action"] is None
                assert door["unreadable"] == {
                    "kind": EVENT_ACTION.name,
                    "key": function,
                }
                await bell_fires(3)
                assert named(function) == 1, warned
                script.when("Which one", _LIST)
                await person.write(context, "Which one is damaged?")
                assert await person.told(context, "Damaged: ") == "Damaged: True False"
                # A resume before the repair pauses it once more, and no oftener.
                await resume(door["event_id"])
                await bell_fires(3)
                door = await pauses(function)
                assert named(function) == 2, warned

            waiting = [
                key
                for key, row in _stored(root, context, EVENT_OCCURRENCE.name).items()
                if row.get("waits") and row["subscription_id"] == door["event_id"]
            ]
            assert waiting
            async with damaged_rows(
                root, context, EVENT_OCCURRENCE.name, keys=waiting[:1]
            ):
                await resume(door["event_id"])
                door = await pauses(waiting[0])
                assert door["unreadable"] is None
                await bell_fires(2)
                assert named(waiting[0]) == 1, warned
                activity = await person.rows(f"{events}/activity")
                marked = [row for row in activity if row["kind"] == "unreadable"]
                assert [row["activity_id"] for row in marked] == waiting[:1]
                assert marked[0]["event_id"] == door["event_id"]
                assert len(activity) > 5
                history = f"/ui-api/v1/contexts/{context}/activity"
                assert (await person.view(history, filter="all"))["items"]

            await resume(door["event_id"])

            async def ran() -> bool | None:
                rows = await person.rows(
                    f"{events}/activity", event_id=door["event_id"]
                )
                ended = {row["activity_id"]: row.get("outcome") for row in rows}
                return {ended[key] for key in waiting} == {"succeeded"} or None

            await person.until(ran, "what waited to run", context=context)
            assert (await trigger("door"))["status"] == "active"
            assert await person.damage_told(context) == {
                (EVENT_ACTION.name, function),
                (EVENT_OCCURRENCE.name, waiting[0]),
            }
            figures = await person.view(f"/ui-api/v1/contexts/{context}/observability")
            assert figures["failed_code_run_count"] == 0
        assert "record" in script.asked() and function in script.asked()


async def test_a_function_damaged_after_its_code_was_submitted_pauses_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str]
) -> None:
    """The firing met by the damage waits like the ones after it, and runs once."""

    root = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        async with open_lane_host(root) as host:
            person = Person(host, may_fail="door")
            context = await person.workspace("Archive")
            events = f"/ui-api/v1/contexts/{context}/events"

            async def trigger(name: str) -> Json:
                rows = await person.rows(events)
                [row] = [row for row in rows if row["name"] == name]
                return row

            async def fires(name: str, more: int) -> None:
                before = int(str((await trigger(name))["fire_count"]))

                async def fired() -> bool | None:
                    count = int(str((await trigger(name))["fire_count"]))
                    return count >= before + more or None

                await person.until(fired, f"{name} to fire", context=context)

            async def paused() -> Json | None:
                row = await trigger("door")
                return row if row["status"] == "paused" else None

            def firings() -> dict[str, Json]:
                return {
                    key: row
                    for key, row in _stored(
                        root, context, EVENT_OCCURRENCE.name
                    ).items()
                    if row["subscription_id"] == door["event_id"]
                }

            script.when("Watch the door", _WATCH)
            await person.write(context, "Watch the door")
            await person.told(context, "Watching.")
            await fires("door", 1)
            door = await trigger("door")
            [function] = [
                key
                for key, row in _stored(root, context, EVENT_ACTION.name).items()
                if row["name"] == "door"
            ]
            async with damaged_as_its_code_is_submitted(
                root, context, function, subscription_id=str(door["event_id"])
            ):
                held = await person.until(paused, "a pause", context=context)
                assert held["pause_reason"] == "record_unreadable"
                assert held["unreadable"] == {
                    "kind": EVENT_ACTION.name,
                    "key": function,
                }
                await fires("bell", 3)
                assert sum(function in said for said in warned) == 1, warned
                waiting = [key for key, row in firings().items() if row.get("waits")]
                assert waiting

            await person.change("POST", f"{events}/{door['event_id']}/resume")

            async def ran() -> bool | None:
                rows = await person.rows(
                    f"{events}/activity", event_id=door["event_id"]
                )
                ended = {row["activity_id"]: row.get("outcome") for row in rows}
                return {ended[key] for key in waiting} == {"succeeded"} or None

            await person.until(ran, "the firing that met the damage", context=context)
            figures = await person.view(f"/ui-api/v1/contexts/{context}/observability")
            assert figures["failed_code_run_count"] == 0
