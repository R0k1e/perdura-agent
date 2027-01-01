"""Raw history says what the object is that a record names and does not repeat."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final, NamedTuple

from perdura.abi.notice.message_history import MessageHistoryRecord, NamedObject
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_NAMESPACE_OBSERVED,
    CODE_RUN_SUBMITTED,
)
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED
from perdura.kernel.context.delegation import WORK_DELEGATED
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_UPDATED,
)
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_SETTLEMENT,
    DELEGATION,
    EVENT_ACTION,
    EVENT_OCCURRENCE,
    MESSAGE,
    NAMESPACE_VIEW,
    OPERATION,
    WORK_ITEM,
    WORK_TERMINAL,
)
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_CREATED
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader, StoredKind
from perdura.kernel.syscall.messages import (
    CALL_END_MESSAGE_NAMES,
    SYSCALL_REQUESTED,
)
from pydantic import BaseModel


class _Names(NamedTuple):
    """The row a fact leaves its content to, and the version that began it."""

    kind: StoredKind[BaseModel]
    # None for a fact that names nothing.
    key: Callable[[MessageHistoryRecord], str | None]
    since: int
    # For the one row that each later fact replaces: the lookup that still finds
    # it by `key`. An earlier fact is shown without it.
    latest_by: str | None = None


def _own_id(record: MessageHistoryRecord) -> str:
    return str(record.message_id)


def _field(name: str) -> Callable[[MessageHistoryRecord], str]:
    def key(record: MessageHistoryRecord) -> str:
        data = record.data
        return str(data.get(name)) if isinstance(data, dict) else ""

    return key


def _created_item(record: MessageHistoryRecord) -> str:
    data = record.data
    item = data.get("work_item") if isinstance(data, dict) else None
    return str(item.get("work_item_id")) if isinstance(item, dict) else ""


def _its_action(record: MessageHistoryRecord) -> str | None:
    data = record.data
    held = data.get("subscription") if isinstance(data, dict) else None
    action = held.get("action") if isinstance(held, dict) else None
    return None if action is None else str(action)


# Earlier versions of these facts repeat the object in the record itself.
_NAMED: Final[Mapping[str, _Names]] = MappingProxyType(
    {
        MESSAGE_POSTED: _Names(MESSAGE, _own_id, since=2),
        CONTEXT_MESSAGE_RECEIVED: _Names(MESSAGE, _field("source_message_id"), since=2),
        CODE_RUN_NAMESPACE_OBSERVED: _Names(
            NAMESPACE_VIEW, _field("claim_id"), since=1, latest_by="claim"
        ),
        WORK_CREATED: _Names(WORK_ITEM, _created_item, since=2),
        WORK_COMPLETED: _Names(WORK_TERMINAL, _own_id, since=2),
        WORK_DELEGATED: _Names(DELEGATION, _own_id, since=1),
        CODE_RUN_SUBMITTED: _Names(CODE_RUN, _field("code_run_id"), since=1),
        **dict.fromkeys(
            (EVENT_FIRED, EVENT_SOURCE_CONDITION_FAILED),
            _Names(EVENT_OCCURRENCE, _own_id, since=2),
        ),
        **dict.fromkeys(
            (EVENT_SUBSCRIPTION_REGISTERED, EVENT_SUBSCRIPTION_UPDATED),
            _Names(EVENT_ACTION, _its_action, since=2),
        ),
        CODE_RUN_SETTLED: _Names(CODE_RUN_SETTLEMENT, _field("code_run_id"), since=1),
        **dict.fromkeys(
            (SYSCALL_REQUESTED, *CALL_END_MESSAGE_NAMES),
            _Names(OPERATION, _field("operation_id"), since=2),
        ),
    }
)


def with_named_object(
    rows: RowReader, record: MessageHistoryRecord
) -> MessageHistoryRecord:
    """The record as stored, and the object it names. It reads at most one row."""

    names = _NAMED.get(record.message_name)
    if names is None or record.schema_version < names.since:
        return record
    if (name := names.key(record)) is None:
        return record
    identity = (name,)
    if names.latest_by is not None:
        found = rows.keys(names.kind, names.latest_by, *identity)
        newest = rows.page(names.kind, RowPage(limit=1, newest_first=True))
        if not found or not newest or found[0][0] != newest[0][0]:
            return record
        ((_number, identity),) = found
    named = _named_object(rows, names.kind, identity)
    return record.model_copy(update={"named": named})


def _named_object(
    rows: RowReader, kind: StoredKind[BaseModel], key: tuple[str, ...]
) -> NamedObject:
    try:
        row = rows.get(kind, *key)
    except StoredRowInvalid as error:
        return NamedObject(kind=kind.name, unreadable=str(error))
    if row is None:
        return NamedObject(
            kind=kind.name,
            unreadable=f"The store holds no such row; kind={kind.name!r} key={key!r}",
        )
    return NamedObject(kind=kind.name, stored=row.model_dump(mode="json"))


__all__ = ["with_named_object"]
