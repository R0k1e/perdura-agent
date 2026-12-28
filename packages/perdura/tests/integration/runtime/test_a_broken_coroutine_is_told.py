"""A producer can fail while the Agent keeps working on the same queue."""

import asyncio
from pathlib import Path

import pytest
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider
from perdura.kernel.context.code_run_state import CODE_RUN_STILL_RUNNING
from perdura.primitive.identities import ContextId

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
assert isinstance((await asyncio.gather(broken, return_exceptions=True))[0], ValueError)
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
        ("always", _START + "asyncio.create_task(produce(1))", 1, "failed"),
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
    ("take", "expected"),
    [
        (
            """try:
    async with asyncio.TaskGroup() as group:
        group.create_task(produce(1))
except* ValueError:
    pass""",
            "succeeded",
        ),
        (
            """try:
    await asyncio.create_task(produce(1))
except ValueError:
    pass""",
            "succeeded",
        ),
        (
            """task = asyncio.create_task(produce(1))
await asyncio.wait([task])
assert isinstance(task.exception(), ValueError)""",
            "succeeded",
        ),
        (
            """task = asyncio.create_task(produce(1))
task.add_done_callback(lambda done: done.exception())""",
            "succeeded",
        ),
        (
            """tasks = [asyncio.create_task(produce(1))]
tasks.extend(asyncio.create_task(stop.wait()) for _ in range(49))
results = await asyncio.gather(*tasks, return_exceptions=True)
assert isinstance(results[0], ValueError)""",
            "succeeded",
        ),
        (
            """tasks = [asyncio.create_task(produce(1)), asyncio.create_task(stop.wait())]
done, _ = await asyncio.wait(tasks)
assert any(isinstance(task.exception(), ValueError) for task in done)""",
            "succeeded",
        ),
        pytest.param(
            """tasks = [asyncio.create_task(produce(1)), asyncio.create_task(stop.wait())]
await asyncio.wait(tasks)""",
            "failed",
            id="wait-without-retrieval",
        ),
        (
            """tasks = [asyncio.create_task(produce(1)), asyncio.create_task(stop.wait())]
async for task in asyncio.as_completed(tasks):
    if task.exception():
        assert isinstance(task.exception(), ValueError)""",
            "succeeded",
        ),
        (
            """broken = asyncio.create_task(produce(1))
broken.add_done_callback(lambda task: None)
await stop.wait()
assert isinstance(broken.exception(), ValueError)""",
            "succeeded",
        ),
        (
            """results = await asyncio.gather(produce(1), asyncio.sleep(0), return_exceptions=True)
assert isinstance(results[0], ValueError)""",
            "succeeded",
        ),
        (
            """task = asyncio.create_task(produce(1))
task.cancel()""",
            "succeeded",
        ),
    ],
)
async def test_a_taken_exception_or_cancellation_adds_no_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, take: str, expected: str
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Run the queue",
            _PIPELINE
            + """asyncio.create_task(consume())
async def signal():
    await asyncio.sleep(0)
    await queue.put(9)
asyncio.create_task(signal())
"""
            + take,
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
            assert sorted(row["status"] for row in runs) == [expected, "succeeded"]
            assert not _reminders(script)


async def test_a_burst_of_failures_wakes_the_model_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Start the batch",
            """import asyncio
stop = asyncio.Event()
again = asyncio.Event()
async def download(number):
    if number % 2:
        raise ValueError(f"broken {number}")
    raise LookupError(f"missing {number}")
for number in range(500):
    asyncio.create_task(download(number))
await again.wait()
for number in range(500, 520):
    asyncio.create_task(download(number))
    await asyncio.sleep(0)
await me.dashboard.send("More attempted")
await stop.wait()
""",
            background=True,
        )
        script.when("More downloads", "again.set()")
        script.when("Stop downloads", "stop.set()")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Downloads")
            await person.write(agent, "Start the batch")

            async def heard() -> bool | None:
                return bool(_reminders(script)) or None

            await person.until(heard, "the first failure reminder")
            await person.write(agent, "More downloads")
            await person.told(agent, "More attempted")
            await person.rests(agent)
            state = await host.read(read_test_context_state, ContextId(agent))
            stored = state.inputs_named(CODE_RUN_STILL_RUNNING)
            requests = [
                payload
                for payload in script.received_payloads
                if "code_run.still_running" in str(payload)
            ]
            notices = _reminders(script)
            assert (len(stored), len(requests), len(notices)) == (1, 1, 1), notices[:2]
            [notice] = notices
            assert notice["failure_count"] == 500
            assert notice["failure_lines"] == [7, 8]
            assert "LookupError: missing 0" in str(notice["note"])
            assert "in download" in str(notice["note"])
            await person.write(agent, "Stop downloads")
            runs = await _settled(person, agent, 3)
            assert any(run["status"] == "failed" for run in runs)


async def test_failure_reminders_keep_their_own_quiet_intervals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            "Start jobs",
            """import asyncio
requests = asyncio.Queue()
async def job(number):
    raise ValueError(f"job {number}")
await me.dashboard.send("Ready")
while (number := await requests.get()) is not None:
    task = asyncio.create_task(job(number))
    while not task.done():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    await me.dashboard.send(f"Attempt {number}")
""",
            background=True,
            progress_reminder=0,
        )
        for number in range(6):
            script.when(f"Run job {number}", f"await requests.put({number})")
        script.when("Stop jobs", "await requests.put(None)")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, "Start jobs")
            await person.told(agent, "Ready")
            loop = asyncio.get_running_loop()
            now = loop.time
            offset = 0.0
            monkeypatch.setattr(loop, "time", lambda: now() + offset)

            async def attempt(number: int) -> None:
                await person.write(agent, f"Run job {number}")
                await person.told(agent, f"Attempt {number}")
                await person.rests(agent)

            async def heard_count(expected: int) -> None:
                async def heard() -> bool | None:
                    return len(_reminders(script)) >= expected or None

                await person.until(heard, f"{expected} reminders")
                await person.rests(agent)

            async def advance(seconds: float, expected: int) -> None:
                nonlocal offset
                offset += seconds
                await asyncio.sleep(0)
                await heard_count(expected)

            await attempt(0)
            await heard_count(1)
            assert len(_reminders(script)) == 1
            first = _reminders(script)[0]
            assert member(first, "stopped_at")["line"] == 5
            assert "in job" in str(first["note"])
            await attempt(1)
            await attempt(2)
            assert len(_reminders(script)) == 1
            await advance(30, 2)
            assert [item["failure_count"] for item in _reminders(script)] == [1, 2]
            await attempt(3)
            await advance(30, 2)
            assert len(_reminders(script)) == 2
            await advance(30, 3)
            assert len(_reminders(script)) == 3
            await advance(3 * 3600, 3)
            await attempt(4)
            await heard_count(4)
            assert len(_reminders(script)) == 4
            await attempt(5)
            await advance(30, 5)
            assert len(_reminders(script)) == 5
            await person.write(agent, "Stop jobs")
            await _settled(person, agent, 8)
