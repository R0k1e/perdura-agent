"""Measure a Host start over thirty aged workspaces, then its first Home and Receipts.

`--seed` creates the workspaces through a test Host and writes four settled
Runs of Steps into each store. `--start` measures one fresh process: Host
start to ready, the first Home read and the first Receipts read, peak memory,
and how many Contexts loaded their history. Without arguments it seeds 12 and
240 Steps per workspace and measures both. `--parked` then wakes each
workspace once by a message and parks it, so every one starts with a parked
Run holding its parking Step's unread report. From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_host_start.py
"""

import argparse
import asyncio
import json
import os
import resource
import subprocess
import sys
import traceback
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import anyio
import httpx
import pytest
from helpers.context_definitions import context_message_registry
from helpers.conversation_runs import post_directed_message
from helpers.dated_receipt_history import END, dated_workspace
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.long_context_history import long_context
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_context_state_commit,
)
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.primitive.identities import CommandId, CommandName, ContextId, LogPosition

WORKSPACES = 30
SAMPLES = 3
_SPARES = SpareSandboxProcesses.__init__


def _without_spares(self, *, registry, capacity):
    _SPARES(self, registry=registry, capacity=0)


SpareSandboxProcesses.__init__ = _without_spares


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
        transport=httpx.ASGITransport(app=app),
        base_url="http://perdura.test",
    )


def _aged(current: ContextState, steps_per_run: int):
    owner = current.record.context_id
    fixture = long_context(runs=5, steps_per_run=steps_per_run, messages_per_run=7)
    dated, facts = dated_workspace(fixture, owner, steps_per_run)
    kept = {run.invocation.run_id for run in dated.runs}
    facts = (
        *(fact for fact in facts if fact.meta.name != CONTEXT_OPENED),
        *(
            message
            for message in fixture.log.values()
            if getattr(message.data, "run_id", None) in kept
        ),
    )
    # The latest Step was idle maintenance, so the workspace is at rest: no
    # wake or maintenance Run starts while the Host is measured.
    *earlier, latest = dated.steps
    steps = (*earlier, latest.model_copy(update={"mode": StepMode.MAINTENANCE}))
    aged = current.model_copy(
        update={
            "log_position": LogPosition(current.log_position + len(facts)),
            "runs": dated.runs,
            "steps": steps,
            "operations": dated.operations,
            "work": dated.work,
            "conversation": dated.conversation,
            # A parked workspace's wake builds its next Step's prompt from
            # the prompts its earlier Steps recorded.
            "step_prompts": fixture.state.step_prompts,
            "prompt_definitions": fixture.state.prompt_definitions,
        }
    )
    return ContextState.model_validate(aged.model_dump(by_alias=True)), facts


async def _park(root: Path, workspaces: list[ContextId]) -> None:
    """Wake each workspace by a message; its one Step parks it."""

    with pytest.MonkeyPatch.context() as patch:
        async with scripted_inference(root, patch, ()) as inference:
            async with open_lane_host(root) as host:
                for owner in workspaces:
                    runtime = host_server_state(host.app).services.runtime
                    if not isinstance(runtime, ContextHostRuntime):
                        raise TypeError("The test Host serves a ContextHostRuntime")
                    runs = len((await runtime.current(owner)).runs)
                    inference.enqueue_response(
                        execute_python_turn(
                            "Waiting for the person.", "await suspend()"
                        )
                    )
                    await post_directed_message(host, str(owner), "Wait for me.")
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=str(owner),
                        predicate=lambda state, runs=runs: len(state.runs) > runs
                        and state.runs[-1].phase is RunPhase.WAITING
                        and not state.has_active_step(),
                        what="the workspace to park",
                    )


async def _seed(root: Path, steps_per_run: int, parked: bool) -> None:
    app = create_test_http_app(root)
    created = []
    async with app.router.lifespan_context(app), _client(app) as http:
        for index in range(WORKSPACES):
            response = await http.post(
                "/ui-api/v1/contexts",
                json={"name": f"workspace {index:02}"},
                headers={"Idempotency-Key": f"aged-workspace-{index}"},
            )
            response.raise_for_status()
            created.append(ContextId(response.json()["context_id"]))
    for owner in created:
        store = await SQLiteMessageLog.open(
            context_store_path(root, owner),
            definitions=context_message_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(owner),
            validate_history=False,
            existing_only=True,
        )
        try:
            current = assemble_context_state(await store.read_complete_state())
            aged, facts = _aged(current, steps_per_run)
            await store.commit_batch(
                command_id=CommandId(f"aged-history:{owner}"),
                command_name=CommandName("benchmark.aged_history"),
                command_fingerprint=CommandFingerprint("c" * 64),
                messages=facts,
                next_state=aged,
                state_plan=plan_context_state_commit(
                    current,
                    aged,
                    resulting_position=aged.log_position,
                    owner_id=store.owner_id,
                ),
            )
        finally:
            await store.close()
    if parked:
        await _park(root, created)


async def _start(root: Path, trace: bool) -> dict[str, float]:
    from perdura.kernel.context.actor import ContextActor  # noqa: PLC0415

    loads: Counter[str] = Counter()
    complete_state = ContextActor.complete_state

    async def counted(self):
        before = self._state
        state = await complete_state(self)
        if state is not before:
            loads[
                " <- ".join(
                    f"{frame.filename.rsplit('/perdura/', 1)[-1]}:{frame.lineno}"
                    for frame in reversed(traceback.extract_stack()[:-1])
                    if "/src/perdura/" in frame.filename
                )[:600]
                if trace
                else "load"
            ] += 1
        return state

    ContextActor.complete_state = counted
    from perdura.infra.runtime.context_execution import (  # noqa: PLC0415
        ContextRunLoop,
    )

    opened: set[str] = set()
    run_loop = ContextRunLoop.run

    async def counted_loop(self, *, task_status=anyio.TASK_STATUS_IGNORED):
        opened.add(str(self.context_id))
        return await run_loop(self, task_status=task_status)

    ContextRunLoop.run = counted_loop
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    started = perf_counter()
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app), _client(app) as http:
        ready = perf_counter()
        # The residency reconcile opens every Context after readiness; the
        # start is settled once each has its execution loop.
        while len(opened) < WORKSPACES + 1:
            await asyncio.sleep(0.05)
        settled = perf_counter()
        settled_loads = sum(loads.values())
        home_start = perf_counter()
        for path in ("/ui-api/v1/workspaces?include_home=true", "/ui-api/v1/attention"):
            (await http.get(path)).raise_for_status()
        home = perf_counter() - home_start
        home_loads = sum(loads.values())
        home_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        receipts_start = perf_counter()
        directory = (await http.get("/ui-api/v1/workspaces")).json()
        (
            await http.get(
                "/ui-api/v1/receipts/period", params={"since": 0, "until": END + 86400}
            )
        ).raise_for_status()
        for item in directory["items"]:
            if item["layer"] == "workspace":
                (
                    await http.get(f"/ui-api/v1/contexts/{item['context_id']}/receipts")
                ).raise_for_status()
        receipts = perf_counter() - receipts_start
    if trace:
        for stack, count in loads.most_common():
            print(count, stack, file=sys.stderr)
    scale = 1 << 20 if sys.platform == "darwin" else 1 << 10
    return {
        "ready_seconds": round(ready - started, 3),
        "settled_seconds": round(settled - started, 3),
        "history_loads_at_start": settled_loads,
        "home_seconds": round(home, 3),
        "history_loads_after_home": home_loads,
        "receipts_seconds": round(receipts, 3),
        "history_loads_after_receipts": sum(loads.values()),
        "max_rss_growth_through_home_mb": round(
            (home_rss - rss) / (1 << 20 if sys.platform == "darwin" else 1 << 10), 1
        ),
        "max_rss_growth_mb": round(
            (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss) / scale, 1
        ),
    }


def _child(*arguments: str) -> dict[str, float]:
    completed = subprocess.run(  # noqa: S603 - reruns this script for a cold process
        (sys.executable, __file__, *arguments),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ,
    )
    return (
        json.loads(completed.stdout.strip().splitlines()[-1])
        if completed.stdout
        else {}
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--start", type=Path)
    parser.add_argument("--steps-per-run", type=int)
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--parked", action="store_true")
    arguments = parser.parse_args()
    if arguments.seed is not None:
        asyncio.run(_seed(arguments.seed, arguments.steps_per_run, arguments.parked))
        return
    if arguments.start is not None:
        print(json.dumps(asyncio.run(_start(arguments.start, arguments.trace))))
        return
    with TemporaryDirectory(prefix="perdura-host-start-") as scratch:
        for steps_per_run in (3, 60):
            root = Path(scratch) / str(steps_per_run)
            _child(
                "--seed",
                str(root),
                "--steps-per-run",
                str(steps_per_run),
                *(("--parked",) if arguments.parked else ()),
            )
            samples = [_child("--start", str(root)) for _ in range(SAMPLES)]
            print(
                json.dumps(
                    {
                        "steps_per_workspace": steps_per_run * 4,
                        "parked": arguments.parked,
                        **{
                            key: median(sample[key] for sample in samples)
                            for key in samples[0]
                        },
                        "load_1m": round(os.getloadavg()[0], 2),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
