"""Resource samples: bounded file, curve figures and the cost of taking them."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from time import process_time
from types import SimpleNamespace

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from helpers.plugin_removal import held_context
from perdura.abi.plugin.provider import UsageMetrics
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.observability_query import resource_report
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.telemetry.resource_sampler import (
    ContextResourceSample,
    ResourceSample,
    ResourceSampleFile,
    ResourceSampler,
    read_resource_samples,
)
from perdura.infra.telemetry.usage_file import UsageLedger, rotated_path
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

pytestmark = pytest.mark.anyio


def _sample(at: float, rss: int, **contexts: int) -> ResourceSample:
    return ResourceSample(
        at=at,
        host_rss_bytes=rss,
        children_rss_bytes=0,
        instance_db_bytes=1,
        contexts={
            ContextId(name): ContextResourceSample(db_bytes=value)
            for name, value in contexts.items()
        },
    )


def test_the_report_states_first_last_and_slope_of_each_series() -> None:
    report = resource_report(
        (_sample(1800.0, 300, a=10), _sample(0.0, 100), _sample(3600.0, 500, a=40))
    )

    series = {(row.context_id, row.metric): row for row in report.series}
    host = series[None, "host_rss_bytes"]
    assert (report.sample_count, host.first, host.last) == (3, 100, 500)
    assert host.slope_per_hour == 400
    context = series[ContextId("a"), "db_bytes"]
    assert (context.sample_count, context.slope_per_hour) == (2, 60)


def test_the_sample_file_keeps_two_bounded_generations(tmp_path: Path) -> None:
    path = tmp_path / "resources.jsonl"
    for max_samples, max_bytes in ((3, 1 << 20), (1000, 400)):
        writer = ResourceSampleFile(path, max_samples=max_samples, max_bytes=max_bytes)
        for index in range(20):
            writer.append(_sample(float(index), index))
        for generation in (path, rotated_path(path)):
            assert generation.stat().st_size <= max_bytes
        assert read_resource_samples(path)[-1].at == 19
    assert len(read_resource_samples(path)) < 20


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


async def _context_store(root: Path, context_id: ContextId) -> LivedContext:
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


class _Contexts:
    """Open Contexts, each asked on its own store; `unreadable` do not answer."""

    def __init__(self, opened: dict[ContextId, LivedContext]) -> None:
        self.opened = opened
        self.unreadable: set[ContextId] = set()
        self.asked: list[ContextId] = []

    def open_position(self, context_id: ContextId) -> LogPosition | None:
        context = self.opened.get(context_id)
        return None if context is None else context.store.position

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        self.asked.append(context_id)
        if context_id in self.unreadable:
            raise ContextRuntimeUnavailableError(context_id)
        return await self.opened[context_id].read(question)


def _directory(*ids: ContextId) -> SimpleNamespace:
    return SimpleNamespace(
        entries=tuple(
            SimpleNamespace(
                intent=SimpleNamespace(context_id=context_id),
                phase=ContextProvisioningPhase.READY,
            )
            for context_id in ids
        )
    )


async def test_a_context_that_does_not_answer_costs_no_other_its_sample(
    tmp_path: Path,
) -> None:
    good, bad, closed = (ContextId(name) for name in ("good", "bad", "closed"))
    contexts = _Contexts(
        {name: await _context_store(tmp_path, name) for name in (good, bad)}
    )
    contexts.unreadable.add(bad)
    sampler = ResourceSampler(
        instance_root=tmp_path,
        contexts=contexts,
        directory=lambda: _directory(bad, good, closed),
        process_rss=lambda: (1, 2),
        clock=lambda: 0.0,
    )

    sample = await sampler.sample()

    assert sample.contexts[good].context_tokens is not None
    assert sample.contexts[bad].context_tokens is None
    assert sample.contexts[bad].db_bytes > 0
    assert closed in sample.contexts
    contexts.asked.clear()
    assert (await sampler.sample(include_closed=False)).contexts.keys() == {good}
    # Nothing was committed in the good one, so only the other is asked again.
    assert contexts.asked == [bad]
    await contexts.opened[good].hears("One more thing")
    await sampler.sample(include_closed=False)
    assert contexts.asked == [bad, bad, good]
    for context in contexts.opened.values():
        await context.close()


async def test_observing_100_contexts_costs_less_than_a_cpu_second_an_hour(
    tmp_path: Path,
) -> None:
    ids = tuple(ContextId(f"context-{index}") for index in range(100))
    contexts = {
        context_id: await _context_store(tmp_path, context_id) for context_id in ids
    }

    directory = _directory(*ids)
    ledger = UsageLedger(tmp_path / "usage.jsonl", max_buckets=10_000, started_at=0.0)
    used = {context_id: held_context(context_id) for context_id in ids}
    now = [0.0]
    sampler = ResourceSampler(
        instance_root=tmp_path,
        contexts=_Contexts(contexts),
        directory=lambda: directory,
        process_rss=lambda: (1, 2),
        clock=lambda: now[0],
    )
    first = await sampler.sample()
    spent = 0.0
    for minute in range(60):
        # A busy Instance: a tenth of its Contexts commit between samples.
        busy = ids[minute % 10 :: 10]
        for context_id in busy:
            await contexts[context_id].is_told(f"What to do in minute {minute}")
            turn = _turn(minute, now[0] + 1)
            used[context_id].write(partial(_ends, turn))
        now[0] += 60
        started = process_time()
        # Usage is asked of a Context that committed, as the Host does.
        for context_id in busy:
            gained = used[context_id].ask(ledger.gained_since(context_id))
            ledger.visit(context_id, gained, ModelPrices())
        ledger.flush()
        last = await sampler.sample()
        spent += process_time() - started
    for context in contexts.values():
        await context.close()

    measured = last.contexts[ids[0]]
    assert measured.cas_bytes == 2000
    assert measured.records is not None and measured.records > 5
    assert measured.context_tokens is not None and measured.context_tokens > 300
    assert first.contexts.keys() == last.contexts.keys()
    assert spent <= 1.0, f"an hour of observation took {spent:.2f}s of CPU"
