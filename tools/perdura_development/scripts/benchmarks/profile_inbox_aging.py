"""Measure Context commits and wake scans as the inbox history ages.

Each history is committed through a real `ContextActor` on SQLite, with the
same commands the Host submits. A read cycle fires a timer event, admits the
execution it wakes, and lets one Step read it and return. A failing cycle
fires an event and admits its execution, which then fails before reading
anything, so every Message still unread waits for the next execution. The
probe then times, on the aged Context, one subscription's registration, its
event's admission into the inbox, the release of input assigned to ended
executions that every reduced Message runs, the next wake's scan of pending
input, that wake's admission and its failure.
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

from helpers.aging_context import CONTEXT_ID, SOURCE, open_aging_context
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.conversation_projection import (
    reconcile_settled_conversation_input,
)
from perdura.kernel.context.execution_input import pending_context_wake_deliveries
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.primitive.identities import MessageId, OccurredAt

PROBES = 5
# (read cycles, failing cycles): a tenfold read history, then tenfold failures.
SIZES = ((30, 10), (300, 10), (300, 100))
# Release ignores which Message it follows; any reduced Message will do.
REDUCED = Message(
    meta=MessageMeta(
        name=CONTEXT_OPENED, id=MessageId("probe"), at=OccurredAt(1), source=SOURCE
    ),
    data=ContextOpened(
        context_id=CONTEXT_ID,
        provisioning_message_id=MessageId("provisioned"),
        responsible_endpoint_id=context_endpoint_id(CONTEXT_ID),
    ),
)


async def _measure(root: Path, read_cycles: int, failing_cycles: int) -> dict:
    async with open_aging_context(root) as context:
        for index in range(read_cycles):
            await context.read_wake(f"read-{index}")
        for index in range(failing_cycles):
            await context.failing_wake(f"failing-{index}")
        samples: dict[str, list[float]] = {
            "registration_ms": [],
            "event_admission_ms": [],
            "release_ms": [],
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
            reconcile_settled_conversation_input(context.state, REDUCED)
            samples["release_ms"].append((perf_counter() - start) * 1000)
            start = perf_counter()
            pending_context_wake_deliveries(context.state, context.definitions)
            samples["wake_scan_ms"].append((perf_counter() - start) * 1000)
            run_id, elapsed = await context.admit(label, fired)
            samples["wake_admission_ms"].append(elapsed)
            await context.start(label, run_id)
            samples["failure_ms"].append(await context.fail(label, run_id))
        inbox = context.state.inbox
        return {
            "read_cycles": read_cycles,
            "failing_cycles": failing_cycles,
            "frames": len(inbox.frames),
            "deliveries": len(inbox.deliveries),
            "deliveries_of_oldest_unread": len(
                inbox.deliveries_of_message(MessageId("failing-0-event"))
            ),
            "runs_holding_pending": len(
                {
                    item.run_id
                    for item in inbox.deliveries
                    if item.phase is RunInboxDeliveryPhase.PENDING
                }
            ),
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
