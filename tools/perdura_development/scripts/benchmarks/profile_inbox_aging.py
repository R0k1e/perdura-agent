"""Measure Context commits and wake scans as the inbox history ages.

Each history is committed through a real `ContextActor` on SQLite, with the
same commands the Host submits. A read cycle fires a timer event, admits the
native Inference it wakes, and lets it read the event and reply. A failing
cycle fires an event and admits its Inference, which then fails before reading
anything, so its input stays held for that Inference's retry. The probe then
times, on the aged Context, one subscription's registration, its event's
admission into the inbox, the settling of inputs whose consumer ended that
every reduced Message runs, the next wake's scan of pending input, that wake's
admission and its failure.
From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_inbox_aging.py
"""

import asyncio
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from helpers.aging_context import open_aging_context
from perdura.kernel.context.execution_input import pending_context_event_origins
from perdura.kernel.inbox.settling import settle_ended_inputs

PROBES = 5
# (read cycles, failing cycles): a tenfold read history, then tenfold failures.
SIZES = ((30, 10), (300, 10), (300, 100))


async def _measure(root: Path, read_cycles: int, failing_cycles: int) -> dict:
    async with open_aging_context(root) as context:
        for index in range(read_cycles):
            await context.read_wake(f"read-{index}")
        for index in range(failing_cycles):
            await context.failing_wake(f"failing-{index}")
        samples: dict[str, list[float]] = {
            "registration_ms": [],
            "event_admission_ms": [],
            "settle_ms": [],
            "wake_scan_ms": [],
            "wake_admission_ms": [],
            "failure_ms": [],
        }
        for index in range(PROBES):
            label = f"probe-{index}"
            samples["registration_ms"].append(await context.register_timer(label))
            fired, elapsed = await context.fire_timer(label)
            samples["event_admission_ms"].append(elapsed)
            start = perf_counter()
            settle_ended_inputs(context.state)
            samples["settle_ms"].append((perf_counter() - start) * 1000)
            start = perf_counter()
            pending_context_event_origins(context.state, context.definitions)
            samples["wake_scan_ms"].append((perf_counter() - start) * 1000)
            inference_id, elapsed = await context.admit(label, fired)
            samples["wake_admission_ms"].append(elapsed)
            samples["failure_ms"].append(await context.fail(label, inference_id))
        inbox = context.state.inbox
        return {
            "read_cycles": read_cycles,
            "failing_cycles": failing_cycles,
            "live_inputs": len(inbox.entries),
            "settled_inputs": len(inbox.settled_key_set()),
            **{name: round(median(values), 3) for name, values in samples.items()},
            "load_1m": round(os.getloadavg()[0], 2),
        }


async def main() -> None:
    with TemporaryDirectory(prefix="perdura-inbox-aging-") as scratch:
        for read_cycles, failing_cycles in SIZES:
            root = Path(scratch) / f"{read_cycles}-{failing_cycles}"
            root.mkdir()
            print(
                json.dumps(await _measure(root, read_cycles, failing_cycles)),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
