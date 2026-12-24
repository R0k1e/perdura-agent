"""The last version of each result and application the person has viewed.

The person owns one Instance, so what they have viewed is Instance state and
every Dashboard surface reads one answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field

RECORD_DASHBOARD_SEEN = CommandName("instance.record_dashboard_seen")
DASHBOARD_SEEN_RECORDED: MessageName = parse_message_name(
    "instance.dashboard_seen_recorded"
)


class DashboardSeenRecord(BaseModel):
    """One subject and the version the person last viewed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: DashboardSeenKind
    context_id: ContextId
    subject: str = Field(min_length=1)
    version: int = Field(ge=0)


class InstanceDashboardSeenState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[DashboardSeenRecord, ...] = ()

    def seen_version(
        self, kind: DashboardSeenKind, context_id: ContextId, subject: str
    ) -> int | None:
        versions = _SEEN_VERSIONS.of(self, lambda: _seen_versions(self.records))
        return versions.get((kind, context_id, subject))

    def is_unseen(
        self,
        kind: DashboardSeenKind,
        context_id: ContextId,
        subject: str,
        version: int,
    ) -> bool:
        """Whether the person has not viewed this version.

        Result and receipt versions are ordered. An older one is covered by a newer view.
        An application revision is a content digest with no order, so only the
        revision last viewed is covered.
        """

        seen = self.seen_version(kind, context_id, subject)
        if seen is None:
            return True
        if kind is not DashboardSeenKind.APPLICATION:
            return version > seen
        return version != seen


type _SeenKey = tuple[DashboardSeenKind, ContextId, str]


def _seen_versions(records: tuple[DashboardSeenRecord, ...]) -> dict[_SeenKey, int]:
    versions: dict[_SeenKey, int] = {}
    for record in records:
        versions.setdefault(
            (record.kind, record.context_id, record.subject), record.version
        )
    return versions


_SEEN_VERSIONS: DerivedIndex[InstanceDashboardSeenState, dict[_SeenKey, int]] = (
    DerivedIndex()
)


class RecordDashboardSeen(BaseModel):
    """Complete deterministic input for one viewed record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: DashboardSeenRecord
    message_id: MessageId
    occurred_at: OccurredAt


class DashboardSeenRecorded(BaseModel):
    """The only durable viewed fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: DashboardSeenRecord


def record_dashboard_seen(tx: InstanceTransaction, data: RecordDashboardSeen) -> None:
    """Ordered subjects keep their highest viewed version. Applications keep their latest."""

    incoming = data.record
    current = tx.rows.dashboard_seen.seen_version(
        incoming.kind, incoming.context_id, incoming.subject
    )
    if (
        incoming.kind is DashboardSeenKind.APPLICATION
        or current is None
        or current < incoming.version
    ):
        tx.put(incoming)
    tx.fact(DASHBOARD_SEEN_RECORDED, DashboardSeenRecorded(record=incoming))


__all__ = [
    "DASHBOARD_SEEN_RECORDED",
    "RECORD_DASHBOARD_SEEN",
    "DashboardSeenRecord",
    "DashboardSeenRecorded",
    "InstanceDashboardSeenState",
    "RecordDashboardSeen",
    "record_dashboard_seen",
]
