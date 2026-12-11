"""Measure planning a commit that rebuilds every Step of a long Context.

A commit validated as a whole Context state rebuilds each Step as an equal new
object, so the Step partition is planned across every Step. The Context holds
one Run of settled Steps, each recording a namespace observation. The first
commit stores each Step's observation once; each later commit is the steady
state. From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_step_revalidation_commit.py
"""

import json
from statistics import median
from time import perf_counter

from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.observed_step_history import (
    with_observed_namespaces,
    with_revalidated_steps,
)
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.primitive.identities import LogPosition

STEPS = 650
VARIABLES = 300
EXCERPT_BYTES = 256
COMMITS = 10


def _seconds(previous: ContextState, resulting: ContextState) -> float:
    start = perf_counter()
    plan_context_state_commit(
        previous,
        resulting,
        resulting_position=LogPosition(previous.log_position + 1),
        owner_id=ActorStateOwnerId(str(LONG_CONTEXT_ID)),
    )
    return perf_counter() - start


def main() -> None:
    state = with_observed_namespaces(
        long_context(runs=1, steps_per_run=STEPS, messages_per_run=0).state,
        variables=VARIABLES,
        excerpt_bytes=EXCERPT_BYTES,
    )
    samples = []
    for _ in range(COMMITS + 1):
        rebuilt = with_revalidated_steps(state)
        samples.append(_seconds(state, rebuilt))
        state = rebuilt
    print(
        json.dumps(
            {
                "steps": STEPS,
                "observation_bytes_per_step": VARIABLES * EXCERPT_BYTES,
                "first_commit_seconds": round(samples[0], 4),
                "later_commit_median_seconds": round(median(samples[1:]), 4),
                "later_commit_max_seconds": round(max(samples[1:]), 4),
            }
        )
    )


if __name__ == "__main__":
    main()
