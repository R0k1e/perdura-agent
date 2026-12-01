"""Measured Step and inference inputs needed for receipts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.execution.usage import (
    InferenceUsageRecord,
    ModelPriceLookup,
    RecordedInferenceCompletionInvalid,
    inference_usage_record,
    price_recorded_usage,
    step_execution_ms,
    step_inference_ms,
    total_usage,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import RunId, StepId, StepSeq, WorkItemId
from pydantic import BaseModel, ConfigDict


class ReceiptCharge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    terminal_at: float
    model_id: str | None
    calls: tuple[UsageMetrics, ...]

    @classmethod
    def from_inference(cls, record: InferenceUsageRecord) -> ReceiptCharge:
        return cls.model_construct(
            terminal_at=record.terminal_at,
            model_id=record.model_id,
            calls=record.spend_usages(lambda _: None),
        )

    @classmethod
    def from_operation(
        cls, state: ContextState, operation: OperationRecord
    ) -> ReceiptCharge | None:
        try:
            record = inference_usage_record(state, state.record.context_id, operation)
        except RecordedInferenceCompletionInvalid:
            return cls.model_construct(
                terminal_at=float(operation.terminal_clock),
                model_id=recorded_model_id(operation),
                calls=(UsageMetrics(),),
            )
        return None if record is None else cls.from_inference(record)


class ReceiptStepFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    seq: StepSeq
    run_id: RunId
    work_item_ids: tuple[WorkItemId, ...]
    started_at: float
    terminal_at: float | None
    active_until: float | None
    measured_seconds: float | None
    charges: tuple[ReceiptCharge, ...]

    @classmethod
    def from_step(cls, state: ContextState, step: StepProjection) -> ReceiptStepFact:
        started_at = float(step.started_at)
        terminal_at = None if step.terminal_at is None else float(step.terminal_at)
        measured_seconds = None
        active_until = None
        if terminal_at is not None:
            measured = step_inference_ms(state, step.step_id), step_execution_ms(step)
            measured_seconds = sum(ms for ms in measured if ms is not None) / 1000
            active_until = min(terminal_at, started_at + measured_seconds)
        charges = tuple(
            charge
            for operation in state.operations.originated_by_step(step.step_id)
            if (charge := ReceiptCharge.from_operation(state, operation)) is not None
        )
        return cls.model_construct(
            step_id=step.step_id,
            seq=step.seq,
            run_id=step.run_id,
            work_item_ids=step.work_item_ids,
            started_at=started_at,
            terminal_at=terminal_at,
            active_until=active_until,
            measured_seconds=measured_seconds,
            charges=charges,
        )

    @classmethod
    def from_steps(
        cls, state: ContextState, steps: Iterable[StepProjection]
    ) -> tuple[ReceiptStepFact, ...]:
        return tuple(
            cls.from_step(state, step)
            for step in sorted(steps, key=lambda step: step.seq)
        )


@dataclass
class ReceiptSpendInputs:
    """Keep recorded costs and separately combine calls that use current prices."""

    groups: defaultdict[
        tuple[str | None, CostBasis, bool, bool, bool], list[UsageMetrics]
    ] = field(default_factory=lambda: defaultdict(list))
    models: set[str] = field(default_factory=set)

    def add(self, model_id: str | None, calls: Iterable[UsageMetrics]) -> None:
        for usage in calls:
            key = (
                model_id,
                usage.cost_basis,
                usage.input_tokens is not None,
                usage.output_tokens is not None,
                usage.cached_input_tokens is not None,
            )
            self.groups[key].append(usage)
            if model_id is not None:
                self.models.add(model_id)

    def totals(self) -> tuple[tuple[str | None, UsageMetrics], ...]:
        return tuple(
            (model_id, calls[0] if len(calls) == 1 else total_usage(tuple(calls)))
            for (model_id, _, _, _, _), calls in self.groups.items()
        )

    def priced(self, resolve_price: ModelPriceLookup) -> tuple[UsageMetrics, ...]:
        return tuple(
            price_recorded_usage(usage, model_id, resolve_price)
            for model_id, usage in self.totals()
        )
