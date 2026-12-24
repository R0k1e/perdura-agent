"""Resource samples: bounded file, curve figures and the cost of taking them."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from time import process_time
from types import SimpleNamespace

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.provider import UsageMetrics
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
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId, MessageId, OperationId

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
    """Open Contexts, each asked on its own store."""

    def __init__(self, opened: dict[ContextId, LivedContext]) -> None:
        self.opened = opened

    def resident_state(self, context_id: ContextId) -> object:
        return self.opened[context_id]

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.opened[context_id].read(question)


async def test_observing_100_contexts_costs_less_than_a_cpu_second_an_hour(
    tmp_path: Path,
) -> None:
    ids = tuple(ContextId(f"context-{index}") for index in range(100))
    contexts = {
        context_id: await _context_store(tmp_path, context_id) for context_id in ids
    }

    directory = SimpleNamespace(
        entries=tuple(
            SimpleNamespace(
                intent=SimpleNamespace(context_id=context_id),
                phase=ContextProvisioningPhase.READY,
            )
            for context_id in ids
        )
    )
    ledger = UsageLedger(tmp_path / "usage.jsonl", max_buckets=10_000, started_at=0.0)
    turns: dict[ContextId, list[InferenceTurnRecord]] = {key: [] for key in ids}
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
        for context_id in ids[minute % 10 :: 10]:
            await contexts[context_id].is_told(f"What to do in minute {minute}")
            turns[context_id].append(_turn(len(turns[context_id]), now[0] + 1))
        now[0] += 60
        started = process_time()
        for context_id in ids:
            ledger.visit(context_id, turns[context_id], ModelPrices())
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
