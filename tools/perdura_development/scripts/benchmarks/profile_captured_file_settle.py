"""Measure settling one Step exit's captured file reads into a long history.

The Context already holds several thousand settled operations with every
index map built, as a Host that has answered operation questions holds them.
One Step exit then settles 500 captured reads. The batched settle is compared
with appending the same records one at a time. Pass a number of history
Steps (of 250 reads each) and a number of captured reads to measure another
size. From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_captured_file_settle.py
"""

import json
import sys
from functools import reduce
from statistics import median
from time import perf_counter

from helpers.captured_file_history import (
    CAPTURE_CONTEXT,
    CAPTURE_RUN,
    capture_step,
    settle_reads,
    settled_history,
)
from perdura.kernel.operation.records import NativeOperationState

HISTORY_STEPS = 16
HISTORY_READS_PER_STEP = 250
CAPTURED = 500
ROUNDS = 5


def _indexed(state: NativeOperationState) -> NativeOperationState:
    state.of_run(CAPTURE_RUN)
    state.of_context(CAPTURE_CONTEXT)
    state.originated_by_step(capture_step(0))
    state.submitted_by_step(capture_step(0))
    state.invoked_by(CAPTURE_RUN, "absent")
    state.referring_to("absent")
    return state


def main(argv: list[str]) -> None:
    history_steps, captured = (
        (int(argv[0]), int(argv[1])) if argv else (HISTORY_STEPS, CAPTURED)
    )
    history = _indexed(
        settled_history(steps=history_steps, reads_per_step=HISTORY_READS_PER_STEP)
    )
    records = settle_reads(
        NativeOperationState(), step=history_steps, count=captured
    ).operations
    batched = []
    one_by_one = []
    for _ in range(ROUNDS):
        start = perf_counter()
        settle_reads(history, step=history_steps, count=captured)
        batched.append(perf_counter() - start)
        start = perf_counter()
        reduce(lambda state, record: state.append(record), records, history)
        one_by_one.append(perf_counter() - start)
    print(
        json.dumps(
            {
                "existing_operations": len(history.operations),
                "captured_operations": captured,
                "settle_median_seconds": round(median(batched), 4),
                "settle_max_seconds": round(max(batched), 4),
                "one_by_one_append_median_seconds": round(median(one_by_one), 4),
            }
        )
    )


if __name__ == "__main__":
    main(sys.argv[1:])
