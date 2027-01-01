"""An Instance of open Contexts and what observing it for an hour asks."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from perdura.abi.plugin.provider import UsageMetrics
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.telemetry.resource_sampler import ResourceSampler
from perdura.infra.telemetry.usage_file import UsageLedger
from perdura.kernel.context.code_run_state import InferenceTurnRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
)

from helpers.lived_context import LivedContext, open_lived_context
from helpers.plugin_removal import held_context

OBSERVED_MINUTES = 60
BUSY_EACH_MINUTE = 10


def _turn(seq: int, at: float) -> InferenceTurnRecord:
    return InferenceTurnRecord(
        seq=seq,
        message_id=MessageId(f"message-{seq}"),
        inference_id=OperationId(f"inference-{seq}"),
        turn=0,
        completed_at=at,
        finish_reason="stop",
        usages=(UsageMetrics(input_tokens=10, output_tokens=2),),
    )


def _ends(turn: InferenceTurnRecord, tx: ContextTransaction) -> None:
    tx.put(turn)


async def sampled_context(root: Path, context_id: ContextId) -> LivedContext:
    database = context_store_path(root, context_id)
    database.parent.mkdir(parents=True)
    for index in range(200):
        body = (
            context_resources_root(root, context_id)
            / "sha256"
            / f"{index % 40:02x}"
            / f"{index:064x}"
        )
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_bytes(b"x" * 10)
    context = await open_lived_context(database, context_id=context_id)
    for index in range(5):
        await context.hears(f"{index} " + "x" * 300)
    return context


class SampledContexts:
    """Open Contexts, each asked on its own store; `unreadable` do not answer."""

    def __init__(self, opened: dict[ContextId, LivedContext]) -> None:
        self.opened = opened
        self.unreadable: set[ContextId] = set()
        self.asked: list[ContextId] = []

    def open_position(self, context_id: ContextId) -> LogPosition | None:
        context = self.opened.get(context_id)
        return None if context is None else context.store.position

    def reading_store(self, _context_id: ContextId) -> AbstractContextManager[None]:
        return nullcontext()

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        self.asked.append(context_id)
        if context_id in self.unreadable:
            raise ContextRuntimeUnavailableError(context_id)
        return await self.opened[context_id].read(question)


def ready_directory(*ids: ContextId) -> SimpleNamespace:
    return SimpleNamespace(
        entries=tuple(
            SimpleNamespace(
                intent=SimpleNamespace(context_id=context_id),
                phase=ContextProvisioningPhase.READY,
            )
            for context_id in ids
        )
    )


async def observe_100_contexts_for_an_hour(
    root: Path, observing: Callable[[], AbstractContextManager[object]]
) -> SampledContexts:
    """Take a busy hour's samples, each inside `observing`; who was asked.

    A tenth of the Contexts commit between two samples. What they commit, and
    the first sample, which measures everything, are not observation.
    """

    ids = tuple(ContextId(f"context-{index}") for index in range(100))
    contexts = SampledContexts(
        {context_id: await sampled_context(root, context_id) for context_id in ids}
    )
    directory = ready_directory(*ids)
    ledger = UsageLedger(root / "usage.jsonl", max_buckets=10_000, started_at=0.0)
    used = {context_id: held_context(context_id) for context_id in ids}
    now = [0.0]
    sampler = ResourceSampler(
        instance_root=root,
        contexts=contexts,
        directory=lambda: directory,
        process_rss=lambda: (1, 2),
        clock=lambda: now[0],
    )
    first = last = await sampler.sample()
    contexts.asked.clear()
    for minute in range(OBSERVED_MINUTES):
        busy = ids[minute % 10 :: 10]
        assert len(busy) == BUSY_EACH_MINUTE
        for context_id in busy:
            await contexts.opened[context_id].is_told(f"What to do in minute {minute}")
            turn = _turn(minute, now[0] + 1)
            used[context_id].write(partial(_ends, turn))
        now[0] += 60
        with observing():
            # Usage is asked of a Context that committed, as the Host does.
            for context_id in busy:
                gained = used[context_id].ask(ledger.gained_since(context_id))
                ledger.visit(context_id, gained, ModelPrices())
            ledger.flush()
            last = await sampler.sample()
    for context in contexts.opened.values():
        await context.close()

    measured = last.contexts[ids[0]]
    assert measured.cas_bytes == 2000
    assert measured.records is not None and measured.records > 5
    assert measured.context_tokens is not None and measured.context_tokens > 300
    assert first.contexts.keys() == last.contexts.keys()
    return contexts
