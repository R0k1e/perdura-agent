"""Measure committing a Step change on one aged Context store.

The store holds four settled Runs; each commit moves its latest Step to
another Work item and back, which rewrites that Step's records. From the
repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_step_commit.py
"""

import asyncio
import json
import os
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from helpers.dated_receipt_history import WORKSPACES, seed
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

COMMITS = 60
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("step-commit-probe"),
)


def _moved(state: ContextState, index: int) -> ContextState:
    latest = state.steps[-1]
    items = [item.work_item_id for item in state.work.items]
    target = items[index % len(items)]
    return state.with_step_work(
        latest.model_copy(update={"work_item_ids": (target,)})
    ).model_copy(update={"log_position": LogPosition(state.log_position + 1)})


async def _measure(root: Path, steps_per_run: int) -> float:
    owner = WORKSPACES[0]
    async with AsyncExitStack() as stack:
        reads = await seed(root, stack, steps_per_run, owners=(owner,))
        store = reads.logs[owner]
        state = reads.states[owner]
        state.prepare_execution_indexes()
        samples = []
        for index in range(COMMITS):
            name = f"move-{index}"
            resulting = _moved(state, index + 1)
            start = perf_counter()
            await store.commit_batch(
                command_id=CommandId(name),
                command_name=CommandName("benchmark.move"),
                command_fingerprint=CommandFingerprint("b" * 64),
                messages=(
                    Message(
                        meta=MessageMeta(
                            name=CONTEXT_OPENED,
                            id=MessageId(name),
                            at=OccurredAt(1),
                            source=SOURCE,
                        ),
                        data=ContextOpened(
                            context_id=owner,
                            provisioning_message_id=MessageId("provisioned"),
                            responsible_endpoint_id=context_endpoint_id(owner),
                        ),
                    ),
                ),
                next_state=resulting,
                state_plan=plan_context_state_commit(
                    state,
                    resulting,
                    resulting_position=resulting.log_position,
                    owner_id=store.owner_id,
                ),
            )
            samples.append((perf_counter() - start) * 1000)
            state = resulting
        return median(samples)


async def main() -> None:
    with TemporaryDirectory(prefix="perdura-step-commit-") as scratch:
        for steps_per_run in (3, 60):
            milliseconds = await _measure(
                Path(scratch) / str(steps_per_run), steps_per_run
            )
            print(
                json.dumps(
                    {
                        "steps_per_workspace": steps_per_run * 4,
                        "commit_ms": round(milliseconds, 2),
                        "load_1m": round(os.getloadavg()[0], 2),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
