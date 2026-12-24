"""Measured CodeRun and Inference inputs needed for receipts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from math import inf

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.app.step_code_runs import step_number
from perdura.kernel.context.code_run_definitions import served_work_item_ids
from perdura.kernel.context.code_run_state import (
    CodeRunRecord,
    InferenceTurnRecord,
    code_run_public_execution_id,
    inference_turn_public_id,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.execution.usage import (
    ModelCall,
    ModelPriceLookup,
    RecordedInferenceCompletionInvalid,
    inference_usage_record,
    price_recorded_usage,
    step_execution_ms,
    step_inference_ms,
    total_usage,
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.steps import StepProjection
from perdura.primitive.identities import InferenceAddress, WorkItemId
from pydantic import BaseModel, ConfigDict


class ReceiptCharge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    terminal_at: float
    calls: tuple[ModelCall, ...]

    @property
    def model_id(self) -> str | None:
        return self.calls[0].model_id if self.calls else None

    @classmethod
    def from_operation(
        cls, state: ContextState, operation: OperationRecord
    ) -> ReceiptCharge | None:
        try:
            record = inference_usage_record(state, state.record.context_id, operation)
        except RecordedInferenceCompletionInvalid:
            return cls.model_construct(
                terminal_at=float(operation.terminal_clock),
                calls=(ModelCall(model_id=recorded_model_id(operation)),),
            )
        if record is None:
            return None
        return cls.model_construct(terminal_at=record.terminal_at, calls=record.calls)


class ReceiptCodeRunFact(BaseModel):
    """One CodeRun with the model call that wrote it.

    A model call that submitted no code is a fact of its own: it took time and
    spend, and counts as no CodeRun.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: str | None
    number: int
    inference_id: InferenceAddress | None
    work_item_ids: tuple[WorkItemId, ...]
    started_at: float
    terminal_at: float | None
    active_until: float | None
    measured_seconds: float | None
    charges: tuple[ReceiptCharge, ...]

    @classmethod
    def from_step(cls, state: ContextState, step: StepProjection) -> ReceiptCodeRunFact:
        return cls._measured(
            code_run_id=str(step.step_id),
            number=step_number(state, step.seq),
            inference_id=InferenceAddress(str(step.run_id)),
            work_item_ids=step.work_item_ids,
            started_at=float(step.started_at),
            terminal_at=None if step.terminal_at is None else float(step.terminal_at),
            measured=(
                (step_inference_ms(state, step.step_id), step_execution_ms(step))
                if step.terminal_at is not None
                else ()
            ),
            charges=tuple(
                charge
                for operation in state.operations.originated_by_step(step.step_id)
                if (charge := ReceiptCharge.from_operation(state, operation))
                is not None
            ),
        )

    @classmethod
    def from_record(
        cls, state: ContextState, record: CodeRunRecord
    ) -> ReceiptCodeRunFact:
        turn = (
            None
            if record.turn_message_id is None
            else state.code_runs.turn(record.turn_message_id)
        )
        began = None if turn is None else turn.requested_at
        return cls._measured(
            code_run_id=str(record.code_run_id),
            number=record.seq,
            inference_id=code_run_public_execution_id(record),
            work_item_ids=served_work_item_ids(state, record),
            started_at=float(record.submitted_at if began is None else began),
            terminal_at=None if record.settled_at is None else float(record.settled_at),
            measured=(
                None if turn is None else turn_duration_ms(turn),
                None
                if record.started_at is None or record.settled_at is None
                else round((record.settled_at - record.started_at) * 1000),
            ),
            charges=() if turn is None else (_turn_charge(turn),),
        )

    @classmethod
    def from_turn(cls, turn: InferenceTurnRecord) -> ReceiptCodeRunFact:
        return cls._measured(
            code_run_id=None,
            number=turn.seq,
            inference_id=inference_turn_public_id(turn),
            work_item_ids=turn.work_item_ids,
            started_at=float(
                turn.completed_at if turn.requested_at is None else turn.requested_at
            ),
            terminal_at=float(turn.completed_at),
            measured=(turn_duration_ms(turn),),
            charges=(_turn_charge(turn),),
        )

    @classmethod
    def _measured(
        cls,
        *,
        code_run_id: str | None,
        number: int,
        inference_id: InferenceAddress | None,
        work_item_ids: tuple[WorkItemId, ...],
        started_at: float,
        terminal_at: float | None,
        measured: tuple[int | None, ...],
        charges: tuple[ReceiptCharge, ...],
    ) -> ReceiptCodeRunFact:
        seconds = (
            None
            if terminal_at is None
            else sum(part for part in measured if part is not None) / 1000
        )
        return cls.model_construct(
            code_run_id=code_run_id,
            number=number,
            inference_id=inference_id,
            work_item_ids=work_item_ids,
            started_at=started_at,
            terminal_at=terminal_at,
            active_until=None
            if terminal_at is None or seconds is None
            else min(terminal_at, started_at + seconds),
            measured_seconds=seconds,
            charges=charges,
        )


def _turn_charge(turn: InferenceTurnRecord) -> ReceiptCharge:
    return ReceiptCharge.model_construct(
        terminal_at=float(turn.completed_at), calls=turn_calls(turn)
    )


def receipt_code_run_facts(state: ContextState) -> tuple[ReceiptCodeRunFact, ...]:
    """Every fact of a Context in the order it settled, the running ones last.

    CodeRuns run side by side, so their numbers do not order their ends.
    """

    facts = [
        ReceiptCodeRunFact.from_step(state, step)
        for step in sorted(
            legacy_steps.retained_steps(state), key=lambda step: step.seq
        )
    ]
    if not state.code_runs.records and not state.code_runs.turns:
        return tuple(facts)
    facts.extend(
        ReceiptCodeRunFact.from_record(state, record)
        for record in state.code_runs.records
    )
    # A turn no CodeRun names is charged on its own: one that submitted no
    # code, or an earlier model call of a released build's Step.
    named = {
        record.turn_message_id
        for record in state.code_runs.records
        if record.turn_message_id is not None
    }
    facts.extend(
        ReceiptCodeRunFact.from_turn(turn)
        for turn in state.code_runs.turns
        if turn.message_id not in named
    )
    return tuple(
        sorted(
            facts,
            key=lambda fact: (
                inf if fact.terminal_at is None else fact.terminal_at,
                fact.number,
            ),
        )
    )


@dataclass
class ReceiptSpendInputs:
    """Keep recorded costs and separately combine calls that use current prices."""

    groups: defaultdict[
        tuple[str | None, CostBasis, bool, bool, bool], list[UsageMetrics]
    ] = field(default_factory=lambda: defaultdict(list))
    models: set[str] = field(default_factory=set)

    def add(
        self, model_id: str | None, calls: Iterable[ModelCall | UsageMetrics]
    ) -> None:
        for call in calls:
            usage = (
                call.usage or UsageMetrics() if isinstance(call, ModelCall) else call
            )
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
