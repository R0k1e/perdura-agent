"""Resource samples: bounded file, curve figures and the cost of taking them."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.observed_instance import (
    BUSY_EACH_MINUTE,
    OBSERVED_MINUTES,
    SampledContexts,
    observe_100_contexts_for_an_hour,
    ready_directory,
    sampled_context,
)
from helpers.sqlite_work import install_sqlite_work_meter
from helpers.work_counters import (
    count_os_calls,
    count_path_calls,
    counting_executed_lines,
)
from perdura.infra.diagnostics.observability_query import resource_report
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.telemetry.resource_sampler import (
    ContextResourceSample,
    ResourceSample,
    ResourceSampleFile,
    ResourceSampler,
    read_resource_samples,
)
from perdura.infra.telemetry.usage_file import rotated_path
from perdura.primitive.identities import (
    ContextId,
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


async def test_a_size_that_cannot_be_read_is_not_a_size_of_nothing(
    tmp_path: Path,
) -> None:
    owner = ContextId("unread")
    context = await sampled_context(tmp_path, owner)
    contexts = SampledContexts({owner: context})
    sampler = ResourceSampler(
        instance_root=tmp_path,
        contexts=contexts,
        directory=lambda: ready_directory(owner),
        process_rss=lambda: (1, 2),
        clock=lambda: 0.0,
    )
    instance = instance_message_log_path(tmp_path)
    instance.parent.mkdir(parents=True, exist_ok=True)
    content = context_resources_root(tmp_path, owner) / "sha256"
    content.rename(content.with_name("aside"))
    store = context_store_path(tmp_path, owner)
    aside = store.rename(store.with_suffix(".aside"))
    # A link to itself cannot be read, by a superuser either.
    for path in (instance, store, content):
        path.symlink_to(path)
    try:
        sample = await sampler.sample()
    finally:
        store.unlink()
        aside.rename(store)
        await context.close()

    metrics = {row.metric for row in resource_report((sample,)).series}
    assert metrics.isdisjoint({"db_bytes", "cas_bytes", "instance_db_bytes"})
    assert "context_tokens" in metrics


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


async def test_a_context_that_does_not_answer_costs_no_other_its_sample(
    tmp_path: Path,
) -> None:
    good, bad, closed = (ContextId(name) for name in ("good", "bad", "closed"))
    contexts = SampledContexts(
        {name: await sampled_context(tmp_path, name) for name in (good, bad)}
    )
    contexts.unreadable.add(bad)
    sampler = ResourceSampler(
        instance_root=tmp_path,
        contexts=contexts,
        directory=lambda: ready_directory(bad, good, closed),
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


async def test_observing_100_contexts_works_only_for_those_that_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meter = install_sqlite_work_meter(monkeypatch)
    files = count_os_calls(monkeypatch, "scandir", "stat")
    opened = count_path_calls(monkeypatch, "open")
    lines: list[int] = []
    steps: list[int] = []
    listed: list[int] = []
    sized: list[int] = []
    written: list[int] = []

    @contextmanager
    def observing() -> Iterator[None]:
        meter.reset()
        files.reset()
        opened.reset()
        with counting_executed_lines() as executed:
            yield
        lines.append(executed.lines)
        steps.append(meter.steps)
        listed.append(files.counts["scandir"])
        sized.append(files.counts["stat"])
        written.append(opened.total())

    contexts = await observe_100_contexts_for_an_hour(tmp_path, observing)

    # Only what committed is asked, and only its content is listed.
    assert len(contexts.asked) == OBSERVED_MINUTES * BUSY_EACH_MINUTE
    assert max(listed) <= BUSY_EACH_MINUTE
    # A store is three files; the Instance's own and the usage file are the rest.
    assert max(sized) <= 3 * 100 + 5
    # Each write opens the usage file once; the first one also reads what was kept.
    assert sum(written) <= OBSERVED_MINUTES + 4
    # A sample executes up to 39,000 lines and 5,100 SQLite steps.
    assert max(lines) <= 60_000
    assert max(steps) <= 8_000
