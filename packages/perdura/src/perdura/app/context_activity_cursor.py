"""Opaque activity continuation values; authorization belongs to scoped reads."""

from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from enum import StrEnum, unique
from typing import Self

from perdura.abi.plugin.events import SubscriptionId
from perdura.contracts.dashboard.activity import (
    ACTIVITY_PROJECTION_VERSION,
    DashboardWorkActivityFilter,
    DashboardWorkActivityOrdering,
    validate_activity_time_bounds,
)
from perdura.primitive.identities import ContextId, LogPosition, OccurredAt, WorkItemId
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class ActivityCursorPhase(StrEnum):
    MERGE = "merge"
    CREATION = "creation"


class ActivityTimeKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    recorded_at: float = Field(ge=0, allow_inf_nan=False)
    source_seq: int = Field(ge=1)
    source_subposition: int = Field(default=0, le=0)

    def position(self) -> tuple[OccurredAt, LogPosition]:
        return OccurredAt(self.recorded_at), LogPosition(self.source_seq)


class ActivityCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    context_id: ContextId = Field(min_length=1)
    filter: DashboardWorkActivityFilter
    work_item_id: WorkItemId | None = None
    event_id: SubscriptionId | None = None
    since: float | None = None
    until: float | None = None
    projection_version: int = Field(
        default=ACTIVITY_PROJECTION_VERSION,
        ge=ACTIVITY_PROJECTION_VERSION,
        le=ACTIVITY_PROJECTION_VERSION,
    )
    source_high_water: int = Field(ge=0)
    ordering: DashboardWorkActivityOrdering = (
        DashboardWorkActivityOrdering.RECORDED_TIME_DESC_WITH_CREATION_ANCHOR
    )
    before: ActivityTimeKey | None = None
    phase: ActivityCursorPhase = ActivityCursorPhase.MERGE

    @model_validator(mode="after")
    def validate_continuation(self) -> Self:
        validate_activity_time_bounds(self.since, self.until)
        if self.work_item_id is not None and self.event_id is not None:
            raise ValueError("Activity cursor selects one item or event scope")
        if self.projection_version != ACTIVITY_PROJECTION_VERSION:
            raise ValueError("Unsupported activity projection version")
        if (
            self.ordering
            is not DashboardWorkActivityOrdering.RECORDED_TIME_DESC_WITH_CREATION_ANCHOR
        ):
            raise ValueError("Unsupported scoped activity ordering")
        if self.before is not None and self.before.source_seq > self.source_high_water:
            raise ValueError("Activity continuation exceeds its frozen high-water")
        if self.before is None:
            raise ValueError("Activity continuation requires a consumed candidate")
        if self.phase is ActivityCursorPhase.CREATION and self.filter not in (
            DashboardWorkActivityFilter.ALL,
            DashboardWorkActivityFilter.WORK,
        ):
            raise ValueError("Activity filter has no creation anchor")
        if self.phase is ActivityCursorPhase.CREATION and (
            self.work_item_id is not None or self.event_id is not None
        ):
            raise ValueError("Narrowed activity scope has no creation anchor")
        return self


_PREFIX = f"wa{ACTIVITY_PROJECTION_VERSION}."


def encode_activity_cursor(cursor: ActivityCursor) -> str:
    encoded = urlsafe_b64encode(cursor.model_dump_json().encode()).decode().rstrip("=")
    return _PREFIX + encoded


def decode_activity_cursor(
    cursor: str,
    *,
    context_id: ContextId,
    filter: DashboardWorkActivityFilter,
    actual_high_water: LogPosition,
    work_item_id: WorkItemId | None = None,
    event_id: SubscriptionId | None = None,
    since: float | None = None,
    until: float | None = None,
) -> ActivityCursor:
    if len(cursor) > 4096 or not cursor.startswith(_PREFIX):
        raise ValueError("Unsupported activity cursor")
    encoded = cursor[len(_PREFIX) :]
    try:
        decoded = b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        payload = ActivityCursor.model_validate_json(decoded)
    except (ValueError, Base64Error) as error:
        raise ValueError("Malformed activity cursor") from error
    if (
        payload.context_id,
        payload.filter,
        payload.work_item_id,
        payload.event_id,
        payload.since,
        payload.until,
    ) != (context_id, filter, work_item_id, event_id, since, until):
        raise ValueError("Activity cursor belongs to another Context or filter")
    if payload.source_high_water > actual_high_water:
        raise ValueError("Activity cursor exceeds the authorized high-water")
    return payload
