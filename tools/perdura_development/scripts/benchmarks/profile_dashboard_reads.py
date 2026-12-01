"""Measure Dashboard backend reads over a disposable, dated instance.

From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_dashboard_reads.py
"""

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from helpers.dated_receipt_history import (
    DAY,
    END,
    FIRST,
    SAMPLES,
    WORK_NAMES,
    home,
    queries,
    receipts,
    seed,
)
from helpers.long_context_reads import call_context


async def report(root: Path, steps_per_run: int) -> None:
    async with AsyncExitStack() as stack:
        reads = await seed(root, stack, steps_per_run)
        if steps_per_run == 3:
            query = queries(reads)
            days = tuple((FIRST + i * DAY, FIRST + (i + 1) * DAY) for i in range(3))
            for label, bounds in zip(
                (*WORK_NAMES[1:], "All dates", "Three-day range"),
                (*days, None, (FIRST, END)),
                strict=True,
            ):
                period, rows = await receipts(query, bounds)
                first = rows[0]
                print(
                    json.dumps(
                        {
                            "range": label,
                            "period": period.model_dump(mode="json"),
                            "example_items": [
                                {
                                    "goal": item.goal,
                                    "steps": item.summary.step_count,
                                    "active_seconds": item.summary.active_seconds,
                                    "cost": item.summary.cost,
                                }
                                for item in first.items
                            ],
                            "workspaces": len(rows),
                            "item_count": sum(len(row.items) for row in rows),
                        }
                    ),
                    flush=True,
                )

        day_3 = (FIRST + 2 * DAY, END)
        for label, read in (
            ("Home", home),
            (
                "Global statistics, day 3",
                lambda query: query.receipts_period(
                    call_context(),
                    since=day_3[0],
                    until=day_3[1],
                ),
            ),
            (
                "Global statistics, all dates",
                lambda query: query.receipts_period(
                    call_context(),
                    since=0,
                    until=END + DAY,
                ),
            ),
            ("Receipts, day 3", lambda query: receipts(query, day_3)),
            ("Receipts, all dates", lambda query: receipts(query, None)),
        ):
            cold = []
            warm = []
            for _ in range(SAMPLES):
                query = queries(reads)
                for samples in (cold, warm):
                    start = perf_counter()
                    await read(query)
                    samples.append((perf_counter() - start) * 1000)
            print(
                json.dumps(
                    {
                        "steps_per_workspace": steps_per_run * 4,
                        "read": label,
                        "cold_ms": round(median(cold), 2),
                        "warm_ms": round(median(warm), 2),
                    }
                ),
                flush=True,
            )


async def main() -> None:
    with TemporaryDirectory(prefix="perdura-dashboard-reads-") as root:
        for scale in (1, 5, 20):
            await report(Path(root) / str(scale), 3 * scale)


if __name__ == "__main__":
    asyncio.run(main())
