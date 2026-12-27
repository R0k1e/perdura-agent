"""A producer can fail while the Agent keeps working on the same queue."""

from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider

pytestmark = pytest.mark.anyio

_PIPELINE = """import asyncio
queue = asyncio.Queue()
stop = asyncio.Event()
async def produce(number):
    if number == 1:
        raise ValueError("bad batch")
    await queue.put(number)
    await stop.wait()
async def consume():
    while True:
        item = await queue.get()
        if stop.is_set():
            break
        await me.dashboard.send(f"Read {item}")
"""
_START = """for number in range(3):
    asyncio.create_task(produce(number))
asyncio.create_task(consume())
"""
_LATE_READ = """asyncio.create_task(produce(0))
broken = asyncio.create_task(produce(1))
asyncio.create_task(produce(2))
asyncio.create_task(consume())
await stop.wait()
assert isinstance(broken.exception(), ValueError)
"""


def _reminders(script: AgentScript) -> list[Json]:
    reminders = {}
    for first in native_current_inputs(script):
        claimed = first.get("claimed", [])
        assert isinstance(claimed, list)
        for item in (first, *claimed):
            fact = item.get("input", {})
            if fact.get("kind") == "code_run.still_running":
                reminders[fact["message_id"]] = fact["body"]
    return list(reminders.values())


async def _settled(person: Person, agent: str, count: int) -> list[Json]:
    async def ended() -> list[Json] | None:
        runs = await person.code_runs(agent)
        if len(runs) < count or any(row["status"] == "running" for row in runs):
            return None
        return runs

    runs = await person.until(ended, "the programs to settle")
    await person.rests(agent)
    return runs


@pytest.mark.parametrize(
    ("notify", "start", "failures", "outcome"),
    [
        ("on_failure", _START, 1, "failed"),
        ("never", _START, 0, "failed"),
        ("always", _START + "asyncio.create_task(produce(1))", 2, "failed"),
        ("on_failure", _LATE_READ, 1, "succeeded"),
    ],
)
async def test_the_model_hears_of_a_broken_producer_while_the_queue_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notify: str,
    start: str,
    failures: int,
    outcome: str,
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Start the pipeline", _PIPELINE + start, background=True, notify=notify
        )
        script.when("Feed the queue", "await queue.put(9)")
        script.when("Finish the pipeline", "stop.set()\nawait queue.put(10)")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Batches")
            await person.write(agent, "Start the pipeline")
            await person.told(agent, "Read 0")
            await person.told(agent, "Read 2")
            [running] = await person.code_runs(agent)
            assert running["status"] == "running"

            async def heard() -> list[Json] | None:
                notices = _reminders(script)
                return notices if len(notices) >= failures else None

            notices = await person.until(heard, "a reminder for each broken producer")
            await person.write(agent, "Feed the queue")
            await person.told(agent, "Read 9")
            await person.rests(agent)
            for notice in notices:
                assert notice["still_running"] == running["id"]
                assert "ValueError: bad batch" in str(notice["note"])
            await person.write(agent, "Finish the pipeline")

            runs = await _settled(person, agent, 3)
            result = next(row for row in runs if row["id"] == running["id"])
            assert result["status"] == outcome
            assert len(_reminders(script)) == failures
            if outcome == "succeeded":
                return
            detail = await person.view(
                f"/ui-api/v1/contexts/{agent}/code-runs/{result['id']}"
            )
            line = (
                str(detail["code"])
                .splitlines()
                .index('        raise ValueError("bad batch")')
                + 1
            )
            assert member(detail, "stopped_at")["line"] == line
            for notice in notices:
                assert member(notice, "stopped_at")["line"] == line
            error = member(detail, "error")
            assert error["exception_type"] == "ValueError"
            assert f"line {line}, in produce" in str(error["traceback"])
            assert "ValueError: bad batch" in str(error["traceback"])


@pytest.mark.parametrize(
    "take",
    [
        """try:
    async with asyncio.TaskGroup() as group:
        group.create_task(produce(1))
except* ValueError:
    pass""",
        """try:
    await asyncio.create_task(produce(1))
except ValueError:
    pass""",
        """task = asyncio.create_task(produce(1))
await asyncio.wait([task])
assert isinstance(task.exception(), ValueError)""",
        """task = asyncio.create_task(produce(1))
task.add_done_callback(lambda done: done.exception())""",
        """results = await asyncio.gather(produce(1), asyncio.sleep(0), return_exceptions=True)
assert isinstance(results[0], ValueError)""",
        """task = asyncio.create_task(produce(1))
task.cancel()""",
    ],
)
async def test_a_taken_exception_or_cancellation_adds_no_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, take: str
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Run the queue",
            _PIPELINE
            + """asyncio.create_task(consume())
asyncio.create_task(produce(0))
asyncio.create_task(produce(2))
"""
            + take
            + "\nawait queue.put(9)",
            background=True,
        )
        script.when("Stop the queue", "stop.set()\nawait queue.put(10)")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Batches")
            await person.write(agent, "Run the queue")
            await person.told(agent, "Read 9")
            await person.write(agent, "Stop the queue")

            runs = await _settled(person, agent, 2)
            assert all(row["status"] == "succeeded" for row in runs)
            assert not _reminders(script)
