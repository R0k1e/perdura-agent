"""The Job aggregate slice holding one compact prompt record per Step."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Self

from perdura.abi.notice.message import admit_unique_members
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import StepId
from perdura.primitive.identity_span import IdentitySpan, carried_positions
from pydantic import BaseModel, ConfigDict, model_validator


class StepPromptState(BaseModel):
    """Every Step's recorded prompt projection, in the order they committed.

    The tuple order is the order the decision requests committed, which is
    Step order, and it is the order the partition stores its records in. Each
    record's position is answered from one index held beside the value and
    carried through every change, so a lookup never reads the other records.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[StepPromptRecord, ...] = ()

    @model_validator(mode="after")
    def _require_one_record_per_step(self) -> Self:
        step_ids = tuple(record.step_id for record in self.records)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError(
                "StepPromptState.records: a Step records exactly one prompt; "
                f"step_ids={step_ids!r}"
            )
        return self

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> StepPromptState | None:
        """Decide one-record-per-Step over the records a command changed.

        The installed state keeps the positions of the previous one, moved
        only inside the span the change touched.
        """

        del candidate
        admitted = admit_unique_members(
            cls,
            previous=previous,
            fields=fields,
            spans=spans,
            field="records",
            members=lambda state: state.records,
            key=lambda record: record.step_id,
            refusal="StepPromptState.records: a Step records exactly one prompt",
            held_keys=_positions_of,
        )
        if admitted is None or not isinstance(previous, StepPromptState):
            return admitted
        span = spans["records"]
        leaving = {
            record.step_id: position
            for position, record in enumerate(
                previous.records[span.start : span.previous_stop], start=span.start
            )
        }
        arriving = {
            record.step_id: position
            for position, record in enumerate(
                admitted.records[span.start : span.resulting_stop], start=span.start
            )
        }
        _carry(admitted, carried_positions(_positions_of(previous), leaving, arriving))
        return admitted

    def prepare_index(self) -> None:
        """Index recovered prompt records before the first command."""
        _positions_of(self)

    def get(self, step_id: StepId) -> StepPromptRecord | None:
        """The prompt one Step recorded, or None when it recorded none."""

        position = _positions_of(self).get(step_id)
        return None if position is None else self.records[position]

    def recorded(self, record: StepPromptRecord) -> StepPromptState:
        """This state with one Step's prompt appended.

        A Step commits exactly one decision request, so a record for a Step
        that already has one is a reducer divergence rather than a replace.
        The record is already a validated `StepPromptRecord`, and the one
        invariant its arrival can break is decided here against the index.
        """

        positions = _positions_of(self)
        if record.step_id in positions:
            raise ValueError(
                "StepPromptState.recorded: this Step already recorded its "
                f"prompt; step_id={record.step_id!r}"
            )
        appended = StepPromptState.model_construct(records=(*self.records, record))
        _carry(appended, {**positions, record.step_id: len(self.records)})
        return appended


def _built_positions(state: StepPromptState) -> Mapping[StepId, int]:
    # The last record of a Step wins, as the validator admits only one.
    return {record.step_id: position for position, record in enumerate(state.records)}


def _positions_of(state: StepPromptState) -> Mapping[StepId, int]:
    return _POSITIONS_BY_STEP.of(state, lambda: _built_positions(state))


def _carry(state: StepPromptState, positions: Mapping[StepId, int]) -> None:
    remember_carried(
        _POSITIONS_BY_STEP,
        state,
        positions,
        rebuilt=lambda: _built_positions(state),
        name="StepPromptState",
    )


_POSITIONS_BY_STEP: DerivedIndex[StepPromptState, Mapping[StepId, int]] = DerivedIndex()

__all__ = ["StepPromptState"]
