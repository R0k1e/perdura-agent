"""Manual scripted Host measurements; no thresholds, verdicts or gate integration.

Invoke with PYTHONPATH=.:packages/perdura/tests and fresh, explicit
PERDURA_INSTANCE_DIR and PERDURA_TASK_ENVIRONMENT_CACHE_DIR directories.
"""

from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import anyio
import litellm
import pytest
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from loguru import logger
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    IdempotencyKey,
    WorkItemDelegateRequest,
)
from perdura.sdk import (
    ContextId as RemoteContextId,
)
from returns.result import Success


@dataclass(frozen=True)
class HostMeasurement:
    state: ContextState
    opening_steps: int
    wall_seconds: float
    inference_requests: int


def measurement_instance(*, resume_seed: bool = False) -> Path:
    """Admit explicit disposable roots, with opt-in reuse of a workspace seed."""
    roots = []
    for name in ("PERDURA_INSTANCE_DIR", "PERDURA_TASK_ENVIRONMENT_CACHE_DIR"):
        raw = os.environ.get(name)
        if not raw:
            raise ValueError(f"{name} must name an explicit disposable directory")
        declared = Path(raw)
        root = declared.resolve()
        if not declared.is_absolute() or root == Path.home() / ".perdura":
            raise ValueError(f"{name} must be an absolute disposable directory")
        root.mkdir(parents=True, exist_ok=True)
        resumed_instance = (
            resume_seed
            and name == "PERDURA_INSTANCE_DIR"
            and root.is_relative_to(Path.cwd() / ".agent-tmp")
        )
        if any(root.iterdir()) and not resumed_instance:
            raise ValueError(f"{name} must be empty")
        roots.append(root)
    if roots[0] == roots[1]:
        raise ValueError("Instance and environment cache need distinct roots")
    return roots[0]


async def execute_script(
    instance: Path,
    turns: Sequence[ScriptedTurn],
    *,
    spec: ContextCreateSpec | None = None,
) -> HostMeasurement:
    """Execute through the real HTTP/SDK Host boundary and retain canonical facts."""
    monkeypatch = pytest.MonkeyPatch()
    # Initialize the provider library before the scripted HTTP server starts
    # its worker thread, and keep library diagnostics off the JSON stream.
    litellm.suppress_debug_info = True
    logger.remove()
    logger.add(sys.stderr, level="INFO")
    try:
        async with scripted_inference(
            instance,
            monkeypatch,
            (execute_python_turn("Nothing to do yet.", "return"),),
        ) as inference:
            async with open_test_http_client(instance) as client:
                created = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="Execute local scripted measurements.",
                        spec=spec
                        or ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("local-measurement"),
                )
                if not isinstance(created, Success):
                    raise RuntimeError(f"HTTP Context creation failed: {created}")
                context_id = created.unwrap().context_id
                # The opening Run only reads the instructions and ends.
                opening = await _settled_state(client, instance, context_id)
                for turn in turns:
                    inference.enqueue_response(turn)
                started = time.perf_counter()
                delegated = await client.contexts.delegate(
                    RemoteContextId(context_id),
                    WorkItemDelegateRequest(task="Execute the scripted measurement."),
                    idempotency_key=IdempotencyKey("local-measurement-task"),
                )
                if not isinstance(delegated, Success):
                    raise RuntimeError(f"HTTP delegation failed: {delegated}")
                # Step code has no Handle of a delegated WorkItem, so the
                # measurement ends when the Run the task started settles.
                state = await _settled_state(
                    client, instance, context_id, after=len(opening.runs)
                )
                wall = time.perf_counter() - started
                return HostMeasurement(
                    state, len(opening.steps), wall, inference.request_count
                )
    finally:
        monkeypatch.undo()


async def _settled_state(
    client: Client, instance: Path, context_id: str, *, after: int = 0
) -> ContextState:
    while True:
        observed = await client.contexts.state(RemoteContextId(context_id))
        if not isinstance(observed, Success):
            raise RuntimeError(f"HTTP state read failed: {observed}")
        if observed.unwrap().status is ContextExecutionStatus.FAILED:
            raise RuntimeError("Scripted Context failed")
        state = await read_test_context_state(instance, ContextId(context_id))
        if len(state.runs) > after and all(
            run.phase in SETTLED_RUN_PHASES for run in state.runs
        ):
            return state
        await anyio.sleep(0.05)


def scripted_turns(steps: int) -> tuple[ScriptedTurn, ...]:
    if steps < 1:
        raise ValueError("steps must be positive")
    turns = []
    for index in range(steps):
        code = (
            "import time\nfrom pathlib import Path\n"
            "_probe_start = time.perf_counter()\n"
            "await show('constant-payload')\n"
            "print('MBD_SYSCALL', time.perf_counter() - _probe_start)\n"
            f"_probe_file = Path(me.workspace) / 'step-{index}.txt'\n"
            f"_probe_file.write_text('step {index}', encoding='utf-8')\n"
            "await show(path=str(_probe_file))\n"
        )
        turns.append(
            execute_python_turn("Measure a constant syscall and one file show.", code)
        )
    # A show/print Step cannot return before its output has been observed.
    # Keep this separate settlement turn outside both measured series.
    turns.append(
        execute_python_turn("Settle the probe after reading its output.", "return")
    )
    return tuple(turns)


def series_statistics(values: Sequence[float]) -> dict[str, float | int | None]:
    first = statistics.median(values[:10])
    return {
        "samples": len(values),
        "first_ten_median_seconds": first,
        "r30": statistics.median(values[20:30]) / first if len(values) >= 30 else None,
        "r100": statistics.median(values[90:100]) / first
        if len(values) >= 100
        else None,
        "pearson_r": statistics.correlation(range(len(values)), values)
        if len(set(values)) > 1
        else None,
    }


async def run_probe(steps: int) -> dict[str, object]:
    measured = await execute_script(measurement_instance(), scripted_turns(steps))
    non_inference = []
    syscall = []
    for step in sorted(measured.state.steps, key=lambda item: item.seq)[
        measured.opening_steps :
    ][:steps]:
        operation = measured.state.operations.decision_of(step.step_id)
        if (
            operation is None
            or operation.terminal_at is None
            or step.terminal_at is None
            or step.execution is None
        ):
            raise RuntimeError("A measured Step lacks terminal evidence")
        non_inference.append(
            float(
                step.terminal_at
                - step.started_at
                - (operation.terminal_at - operation.requested_at)
            )
        )
        lines = step.execution.text_output.display.splitlines()
        syscall.append(
            float(
                next(
                    line.split()[1] for line in lines if line.startswith("MBD_SYSCALL ")
                )
            )
        )
    return {
        "schema_version": 1,
        "steps": len(non_inference),
        "inference_requests": measured.inference_requests,
        "wall_seconds": measured.wall_seconds,
        "non_inference_seconds": non_inference,
        "constant_syscall_seconds": syscall,
        "non_inference": series_statistics(non_inference),
        "constant_syscall": series_statistics(syscall),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=100)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    profiler = cProfile.Profile() if args.profile else None
    if profiler is not None:
        profiler.enable()
    try:
        print(json.dumps(anyio.run(run_probe, args.steps), sort_keys=True))
    finally:
        if profiler is not None:
            profiler.disable()
            pstats.Stats(profiler, stream=sys.stderr).sort_stats(
                "cumulative"
            ).print_stats(60)


if __name__ == "__main__":
    main()
