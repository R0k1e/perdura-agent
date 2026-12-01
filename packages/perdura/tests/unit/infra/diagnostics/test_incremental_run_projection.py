"""Incremental observations remain equivalent to cold canonical derivation."""

from dataclasses import replace
from threading import Event

import anyio
import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextObservabilityReads
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationState
from perdura.abi.observability import SpanRecord
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.diagnostics import run_projection
from perdura.infra.diagnostics.observability_measurements import usage_totals
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.diagnostics.observation_totals import UsageContributions
from perdura.kernel.context.change_coverage import ContextChangeCoverage
from perdura.kernel.context.current_state import plan_context_state_commit
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.primitive.identities import LogPosition, RunId, StepSeq

RUN = RunId("run-0")


class Reads(LongContextObservabilityReads):
    def __init__(self, fixture):
        super().__init__(fixture)
        self.missing = set()
        self.spans: tuple[SpanRecord, ...] = ()
        self.identity = ("openai", "first-model")
        self.failure = None

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        if self.failure is not None:
            raise self.failure
        return await super().snapshot(context_id)

    async def recorded_prompt(self, *, context_id, operation, state):
        if state.operations.origin_step_id(operation) in self.missing:
            self.prompts.append(operation.request_message_id)
            return None
        return await super().recorded_prompt(
            context_id=context_id, operation=operation, state=state
        )

    def model_identity(self, model_id):
        return self.identity

    async def run_spans(self, *, context_id, run_id):
        return self.spans

    def advance(self, state):
        before = self.fixture.state
        after = state.model_copy(
            update={"log_position": LogPosition(before.log_position + 1)}
        )
        self.coverage.publish(
            plan_context_state_commit(
                before,
                after,
                resulting_position=after.log_position,
                owner_id=ActorStateOwnerId(str(LONG_CONTEXT_ID)),
            )
        )
        self.fixture = replace(self.fixture, state=after)


def truncated(fixture, count):
    state = fixture.state
    steps = state.steps[:count]
    ids = {step.step_id for step in steps}
    return state.model_copy(
        update={
            "steps": steps,
            "runs": (
                state.runs[0].model_copy(
                    update={"step_ids": tuple(step.step_id for step in steps)}
                ),
            ),
            "operations": OperationState(
                operations=tuple(
                    operation
                    for operation in state.operations.operations
                    if state.operations.origin_step_id(operation) in ids
                )
            ),
            "step_prompts": StepPromptState(
                records=tuple(
                    record
                    for record in state.step_prompts.records
                    if record.step_id in ids
                )
            ),
        }
    )


async def cold(reads):
    return await ObservabilityQueryProvider(reads).run_series(LONG_CONTEXT_ID, RUN)


@pytest.mark.anyio
async def test_unchanged_append_and_replace_derive_only_changed_rows(monkeypatch):
    full = long_context(runs=1, steps_per_run=4, messages_per_run=0)
    reads = Reads(LongContext(truncated(full, 2), full.log))
    provider = ObservabilityQueryProvider(reads)
    derived = []
    original = run_projection.step_observation

    def counted(**arguments):
        derived.append(arguments["step"].step_id)
        return original(**arguments)

    monkeypatch.setattr(run_projection, "step_observation", counted)
    initial = await provider.run_series(LONG_CONTEXT_ID, RUN)
    reads.prompts.clear()
    derived.clear()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == initial
    assert (reads.prompts, derived) == ([], [])
    reads.advance(truncated(full, 3))
    appended = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert derived == [full.state.steps[2].step_id]
    assert len(reads.prompts) == 1
    assert appended == await cold(reads)
    step = reads.fixture.state.steps[2]
    changed = step.model_copy(
        update={
            "execution": step.execution.model_copy(
                update={
                    "tool_calls": step.execution.tool_calls * 2,
                    "execution_ms": 123.0,
                }
            )
        }
    )
    reads.advance(
        reads.fixture.state.model_copy(
            update={
                "steps": (*reads.fixture.state.steps[:2], changed),
            }
        )
    )
    derived.clear()
    replaced = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert derived == [changed.step_id]
    assert replaced == await cold(reads)
    assert replaced.summary.tools.call_count == appended.summary.tools.call_count + len(
        step.execution.tool_calls
    )


@pytest.mark.anyio
async def test_promptless_predecessors_and_model_display_are_independent():
    reads = Reads(long_context(runs=1, steps_per_run=4, messages_per_run=0))
    first, second, third, _ = reads.fixture.state.steps
    reads.missing = {first.step_id, second.step_id}
    provider = ObservabilityQueryProvider(reads)
    before = await provider.run_series(LONG_CONTEXT_ID, RUN)
    reads.missing.remove(first.step_id)
    state = reads.fixture.state
    decision = state.operations.decision_of(first.step_id)
    assert decision.terminal_at is not None
    changed = decision.model_copy(update={"terminal_at": decision.terminal_at + 0.25})
    reads.advance(
        state.model_copy(
            update={
                "operations": OperationState(
                    operations=tuple(
                        changed if op.operation_id == decision.operation_id else op
                        for op in state.operations.operations
                    )
                )
            }
        )
    )
    after = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert after == await cold(reads)
    assert after.steps[2].context != before.steps[2].context
    reads.prompts.clear()
    reads.identity = ("renamed-provider", "renamed-model")
    renamed = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert reads.prompts == []
    assert renamed.steps[0].usage.provider == "renamed-provider"
    assert renamed.summary == after.summary


@pytest.mark.anyio
async def test_late_telemetry_and_retention_removal_leave_measured_rows_intact():
    reads = Reads(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    provider = ObservabilityQueryProvider(reads)
    initial = await provider.run_series(LONG_CONTEXT_ID, RUN)
    first = initial.steps[0]
    reads.spans = (
        SpanRecord(
            span_id="root",
            trace_id="trace",
            parent_span_id=None,
            name="step",
            start_ns=0,
            end_ns=100,
            duration_ns=100,
            status_code="OK",
            status_message="",
            service_name="perdura",
            context_id=LONG_CONTEXT_ID,
            run_id=RUN,
            attributes={"perdura.step_id": str(first.step_id)},
        ),
    )
    reads.records = (
        RuntimeDiagnosticRecord(
            diagnostic_id="late",
            severity=RuntimeDiagnosticSeverity.WARNING,
            code=RuntimeDiagnosticCode.INFERENCE_RETRY,
            occurred_at=1,
            summary="Retry recorded",
            context_id=LONG_CONTEXT_ID,
            run_id=RUN,
            step_id=first.step_id,
        ),
    )
    reads.prompts.clear()
    enriched = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert enriched.steps[0].telemetry.retained
    assert enriched.summary.warning_count == 1
    assert reads.prompts == []
    reads.spans = ()
    reads.records = ()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == initial


@pytest.mark.anyio
async def test_gap_eviction_and_owner_replacement_rebuild_and_refuse_unavailability():
    reads = Reads(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    provider = ObservabilityQueryProvider(reads, entry_capacity=1)
    first = await provider.run_series(LONG_CONTEXT_ID, RUN)
    reads.coverage = ContextChangeCoverage(capacity=1)
    reads.prompts.clear()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == first
    assert len(reads.prompts) == 2
    for _ in range(2):
        reads.advance(reads.fixture.state)
    reads.prompts.clear()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == first
    assert len(reads.prompts) == 2
    reads.failure = LookupError("Owner unavailable")
    with pytest.raises(LookupError, match="Owner unavailable"):
        await provider.run_series(LONG_CONTEXT_ID, RUN)
    reads.failure = None
    reads.prompts.clear()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == first
    assert len(reads.prompts) == 2
    oversized = ObservabilityQueryProvider(reads, byte_capacity=1)
    assert await oversized.run_series(LONG_CONTEXT_ID, RUN) == first
    reads.prompts.clear()
    assert await oversized.run_series(LONG_CONTEXT_ID, RUN) == first
    assert len(reads.prompts) == 2


@pytest.mark.anyio
async def test_concurrent_reads_coalesce_and_cancelled_worker_never_publishes(
    monkeypatch,
):
    reads = Reads(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    provider = ObservabilityQueryProvider(reads)
    entered, release = Event(), Event()
    original = run_projection.step_observation

    def blocked(**arguments):
        entered.set()
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise RuntimeError("Test did not release projection worker")
        return original(**arguments)

    monkeypatch.setattr(run_projection, "step_observation", blocked)
    scope = anyio.CancelScope()

    async def abandoned():
        with scope:
            await provider.run_series(LONG_CONTEXT_ID, RUN)

    async with anyio.create_task_group() as group:
        group.start_soon(abandoned)
        await anyio.to_thread.run_sync(entered.wait)
        scope.cancel()
        release.set()
    reads.prompts.clear()
    results = []

    async def read():
        results.append(await provider.run_series(LONG_CONTEXT_ID, RUN))

    async with anyio.create_task_group() as group:
        group.start_soon(read)
        group.start_soon(read)
    assert results[0] == results[1]
    assert len(reads.prompts) == 2


@pytest.mark.anyio
async def test_late_shared_definition_and_lru_eviction_rebuild_equivalent_rows():
    full = long_context(runs=2, steps_per_run=3, messages_per_run=0)
    log = {
        identity: message.model_copy(
            update={"data": message.data.model_copy(update={"retained_input": None})}
        )
        if hasattr(message.data, "retained_input")
        else message
        for identity, message in full.log.items()
    }
    missing = full.state.model_copy(
        update={"prompt_definitions": PromptDefinitionState()}
    )
    reads = Reads(LongContext(missing, log))
    provider = ObservabilityQueryProvider(reads, entry_capacity=1)
    unavailable = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert all(row.context is None for row in unavailable.steps)
    reads.advance(full.state)
    available = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert all(row.context is not None for row in available.steps)
    assert available == await cold(reads)
    await provider.run_series(LONG_CONTEXT_ID, RunId("run-1"))
    reads.prompts.clear()
    assert await provider.run_series(LONG_CONTEXT_ID, RUN) == available
    assert len(reads.prompts) == 3


@pytest.mark.anyio
async def test_commit_during_prompt_read_is_left_for_the_next_captured_snapshot():
    fixture = long_context(runs=1, steps_per_run=3, messages_per_run=0)
    first = fixture.state.steps[0]
    changed = first.model_copy(
        update={
            "execution": first.execution.model_copy(update={"execution_ms": 4321.0})
        }
    )
    resulting = fixture.state.model_copy(
        update={"steps": (changed, *fixture.state.steps[1:])}
    )

    class RacingReads(Reads):
        advanced = False

        async def recorded_prompt(self, **arguments):
            if not self.advanced:
                self.advanced = True
                self.advance(resulting)
            return await super().recorded_prompt(**arguments)

    reads = RacingReads(fixture)
    provider = ObservabilityQueryProvider(reads)
    captured = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert captured == await cold(Reads(fixture))
    current = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert current == await cold(reads)
    assert current.summary.compute_ms != captured.summary.compute_ms


@pytest.mark.anyio
async def test_run_history_visibility_invalidates_retained_prompt_measurements():
    reads = Reads(long_context(runs=1, steps_per_run=4, messages_per_run=0))
    provider = ObservabilityQueryProvider(reads)
    before = await provider.run_series(LONG_CONTEXT_ID, RUN)
    state = reads.fixture.state
    conversation = state.conversation.model_copy(
        update={
            "code_history": CodeHistoryState(
                compacted_text="The first turn is summarized.",
                compacted_until_step_index=StepSeq(0),
                compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
            )
        }
    )
    reads.advance(state.model_copy(update={"conversation": conversation}))
    after = await provider.run_series(LONG_CONTEXT_ID, RUN)
    assert after == await cold(reads)
    assert after.steps[1].context != before.steps[1].context


@pytest.mark.anyio
async def test_replacing_a_usage_contribution_restores_mixed_price_availability():
    reads = Reads(long_context(runs=1, steps_per_run=3, messages_per_run=0))
    view = await cold(reads)
    first, second = view.steps[:2]
    estimated = first.model_copy(
        update={
            "usage": first.usage.model_copy(
                update={
                    "cost_basis": CostBasis.ESTIMATED,
                    "total_cost": 0.25,
                }
            )
        }
    )
    priced = second.model_copy(
        update={
            "usage": second.usage.model_copy(
                update={
                    "cost_basis": CostBasis.PRICE_TABLE,
                    "total_cost": 0.5,
                }
            )
        }
    )
    unpriced = second.model_copy(
        update={
            "usage": second.usage.model_copy(
                update={
                    "cost_basis": CostBasis.NONE,
                    "total_cost": 0,
                }
            )
        }
    )
    totals = UsageContributions()
    totals.add(estimated)
    totals.add(priced)
    assert totals.view() == usage_totals((estimated, priced))
    assert totals.view().cost_basis is CostBasis.NONE
    totals.add(priced, -1)
    totals.add(unpriced)
    assert totals.view() == usage_totals((estimated, unpriced))
    assert totals.view().cost_basis is CostBasis.ESTIMATED


@pytest.mark.anyio
async def test_host_projection_close_releases_cache_and_refuses_new_builds():
    reads = Reads(long_context(runs=1, steps_per_run=2, messages_per_run=0))
    provider = ObservabilityQueryProvider(reads)
    await provider.run_series(LONG_CONTEXT_ID, RUN)
    await provider.aclose()
    with pytest.raises(anyio.ClosedResourceError):
        await provider.run_series(LONG_CONTEXT_ID, RUN)
