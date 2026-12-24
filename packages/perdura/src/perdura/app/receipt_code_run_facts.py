"""Measured CodeRun and Inference inputs needed for receipts."""

from __future__ import annotations

from math import inf

from perdura.kernel.context.code_run_definitions import served_work_item_ids
from perdura.kernel.context.code_run_state import (
    CodeRunRecord,
    InferenceTurnRecord,
    code_run_public_execution_id,
    inference_turn_public_id,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    ModelCall,
    turn_calls,
    turn_duration_ms,
)
from perdura.primitive.identities import InferenceAddress, WorkItemId
from pydantic import BaseModel, ConfigDict


class ReceiptCharge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    terminal_at: float
    calls: tuple[ModelCall, ...]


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
        ReceiptCodeRunFact.from_record(state, record)
        for record in state.code_runs.records
    ]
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
