"""Durable Maintenance round and idle wake identity."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import ChannelId, ContextId, MessageId, RunId
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.run.models import RunInvocation
    from perdura.kernel.run.projections import StepProjection


def normal_steps_since_maintenance(state: ContextState) -> tuple[StepProjection, ...]:
    return tuple(
        state.step(step_id)
        for step_id in state.step_progress_history().normal_since_maintenance
    )


def idle_maintenance_run_id(context_id: ContextId, settlement: MessageId) -> RunId:
    return RunId(
        derive_intent_digest(
            "context.idle-maintenance", str(context_id), str(settlement)
        )
    )


def is_idle_maintenance(invocation: RunInvocation) -> bool:
    settlement = invocation.wake_message_id
    return settlement is not None and invocation.run_id == idle_maintenance_run_id(
        invocation.context_id, settlement
    )


MAINTENANCE_HISTORY_LIMIT = 128


class MaintenanceEntry(BaseModel):
    """One editable note, optionally tied to immutable source messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=24000)
    sources: tuple[MessageId, ...] = Field(default=(), max_length=128)
    channel_id: ChannelId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class MaintenanceEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    standing_context: tuple[MaintenanceEntry, ...] = Field(max_length=128)
    history: tuple[MaintenanceEntry, ...] = Field(max_length=MAINTENANCE_HISTORY_LIMIT)

    @model_validator(mode="after")
    def _unique_ids(self) -> MaintenanceEdit:
        ids = tuple(entry.id for entry in (*self.standing_context, *self.history))
        if len(ids) != len(set(ids)):
            raise ValueError("Maintenance entry IDs must be unique across both tiers")
        return self


class MaintenanceChannelBoundary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    through_message_id: MessageId


class MaintainedContextHistory(BaseModel):
    """The Agent's derived notes and the conversation range they replace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: int = Field(ge=1)
    channel_id: ChannelId
    through_message_id: MessageId
    entries: tuple[Annotated[str, Field(max_length=24000)], ...] = Field(
        default=(), max_length=MAINTENANCE_HISTORY_LIMIT
    )
    edit: MaintenanceEdit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    channel_boundaries: tuple[MaintenanceChannelBoundary, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    def boundaries(self) -> tuple[MaintenanceChannelBoundary, ...]:
        return self.channel_boundaries or (
            MaintenanceChannelBoundary(
                channel_id=self.channel_id, through_message_id=self.through_message_id
            ),
        )

    def through(self, channel: ChannelId) -> MessageId | None:
        return next(
            (
                item.through_message_id
                for item in self.boundaries()
                if item.channel_id == channel
            ),
            None,
        )

    @model_validator(mode="after")
    def _single_representation(self) -> MaintainedContextHistory:
        if self.entries and self.edit is not None:
            raise ValueError("Maintenance must have one editable representation")
        channels = tuple(item.channel_id for item in self.channel_boundaries)
        if len(channels) != len(set(channels)):
            raise ValueError("Maintenance requires one boundary per channel")
        if self.through(self.channel_id) != self.through_message_id:
            raise ValueError("Maintenance primary boundary must be in its channel set")
        return self

    def accepts_output(self, output: MaintainedContextHistory) -> bool:
        if (
            self.model_copy(update={"entries": output.entries, "edit": output.edit})
            != output
        ):
            return False
        return (self.edit is None) == (output.edit is None)
