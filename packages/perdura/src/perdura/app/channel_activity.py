"""Paged interleaved messages and CodeRuns for one conversation channel."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from perdura.abi.plugin.events import MessageEventSource
from perdura.app.channel_views import channel_reader, message_views
from perdura.app.code_run_facts import code_run_fact
from perdura.app.code_run_views import code_run_view
from perdura.contracts.dashboard.channels import (
    DashboardChannelActivityItem,
    DashboardChannelActivityKind,
    DashboardChannelActivityPage,
)
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunStatus,
    DashboardCodeRunView,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.code_inference import inference_of_code
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunOrigin,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunStillRunning,
    InferenceAdmission,
)
from perdura.kernel.context.inference_commands import continued_inference
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    INFERENCE,
    INPUT,
    MESSAGE,
    OPERATION,
    SUBSCRIPTION,
    addressed_inference,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    MessageId,
    OperationId,
    SubscriptionId,
)

_ACTIVITY_CURSOR_PREFIX = "activity:v1:"
_ACTIVE_STATUSES = frozenset(
    {DashboardCodeRunStatus.QUEUED, DashboardCodeRunStatus.RUNNING}
)


@dataclass(frozen=True, slots=True)
class _MessageEntry:
    number: int
    recorded_at: float
    message: PostedCommunicationMessage


@dataclass(frozen=True, slots=True)
class _CodeRunEntry:
    number: int
    recorded_at: float
    record: CodeRunRecord


type _MergedEntry = _MessageEntry | _CodeRunEntry


@dataclass(frozen=True, slots=True)
class _MergedPage:
    entries: tuple[_MergedEntry, ...]
    has_more: bool
    next_msg_before: int | None
    next_run_before: int | None
    next_is_code_run: bool


def encode_activity_cursor(msg_before: int | None, run_before: int | None) -> str:
    msg_part = "" if msg_before is None else str(msg_before)
    run_part = "" if run_before is None else str(run_before)
    return f"{_ACTIVITY_CURSOR_PREFIX}{msg_part}:{run_part}"


def decode_activity_cursor(cursor: str | None) -> tuple[int | None, int | None]:
    if cursor is None:
        return None, None
    if not cursor.startswith(_ACTIVITY_CURSOR_PREFIX):
        raise ValueError(f"Invalid channel activity cursor: {cursor!r}")
    parts = cursor.removeprefix(_ACTIVITY_CURSOR_PREFIX).split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid channel activity cursor: {cursor!r}")
    parsed: list[int | None] = []
    for raw in parts:
        if raw == "":
            parsed.append(None)
        elif raw.isdigit() and int(raw) >= 1:
            parsed.append(int(raw))
        else:
            raise ValueError(f"Invalid channel activity cursor: {cursor!r}")
    return parsed[0], parsed[1]


def _carried_on_inference(
    rows: RowReader, input_name: str, input_body: object, message_id: MessageId
) -> InferenceAdmission | None:
    if input_name == CODE_RUN_SETTLED:
        settled = CodeRunSettlement.model_validate(input_body)
        return inference_of_code(rows, settled.claim.code_run_id)
    if input_name == CODE_RUN_STILL_RUNNING:
        reminder = CodeRunStillRunning.model_validate(input_body)
        return inference_of_code(rows, reminder.code_run_id)
    full = continued_inference(rows, message_id)
    if full is None:
        return None
    return rows.get(INFERENCE, str(full.inference_origin.operation_id))


def _inference_channels(
    rows: RowReader,
    inference_id: InferenceAddress,
    cache: dict[InferenceAddress, frozenset[ChannelId]],
) -> frozenset[ChannelId]:
    cached = cache.get(inference_id)
    if cached is not None:
        return cached
    admission = addressed_inference(rows, inference_id)
    if admission is None or admission.maintenance:
        cache[inference_id] = frozenset()
        return frozenset()
    found: set[ChannelId] = set()
    seen: set[OperationId] = set()
    pending: deque[InferenceAdmission] = deque((admission,))
    while pending:
        current = pending.popleft()
        if current.origin.operation_id in seen:
            continue
        seen.add(current.origin.operation_id)
        if current.communication_origin is not None:
            found.add(current.communication_origin.channel_id)
        input_ids = (current.origin.input_message_id, *current.additional_input_ids)
        for input_id in input_ids:
            message = rows.get(MESSAGE, str(input_id))
            if message is not None:
                found.add(message.channel_id)
            entry = rows.get(INPUT, str(input_id))
            if entry is None:
                continue
            if entry.channel_id is not None:
                found.add(entry.channel_id)
            earlier = _carried_on_inference(
                rows, entry.name, entry.body, entry.message_id
            )
            if earlier is not None:
                pending.append(earlier)
    result = frozenset(found)
    cache[inference_id] = result
    return result


def _code_run_posted_to_channel(
    rows: RowReader, record: CodeRunRecord, channel_id: ChannelId
) -> bool:
    if record.claim_id is None:
        return False
    for operation in rows.where(OPERATION, "claim", str(record.claim_id)):
        if operation.result is None:
            continue
        for message_id in operation.result.committed_message_ids:
            posted = rows.get(MESSAGE, str(message_id))
            if posted is not None and posted.channel_id == channel_id:
                return True
    return False


def _subscription_channel(
    rows: RowReader,
    subscription_id: SubscriptionId,
    cache: dict[SubscriptionId, tuple[bool, ChannelId | None]],
) -> tuple[bool, ChannelId | None]:
    """Whether a subscription decides channel membership, and which channel."""

    cached = cache.get(subscription_id)
    if cached is not None:
        return cached
    subscription = rows.get(SUBSCRIPTION, str(subscription_id))
    if subscription is None:
        result = (False, None)
    elif isinstance(subscription.subscription.source, MessageEventSource):
        result = (True, ChannelId(subscription.subscription.source.channel))
    else:
        result = (True, None)
    cache[subscription_id] = result
    return result


def _code_run_belongs_to_channel(
    rows: RowReader,
    record: CodeRunRecord,
    channel_id: ChannelId,
    inference_cache: dict[InferenceAddress, frozenset[ChannelId]],
    subscription_cache: dict[SubscriptionId, tuple[bool, ChannelId | None]],
) -> bool:
    if record.origin is CodeRunOrigin.MAINTENANCE:
        return False
    if record.origin is CodeRunOrigin.SUBSCRIPTION:
        if record.subscription_id is not None:
            decided, sub_channel = _subscription_channel(
                rows, record.subscription_id, subscription_cache
            )
            if decided:
                return sub_channel == channel_id
        return _code_run_posted_to_channel(rows, record, channel_id)
    if record.inference_id is not None:
        channels = _inference_channels(rows, record.inference_id, inference_cache)
        if channels:
            return channel_id in channels
    return _code_run_posted_to_channel(rows, record, channel_id)


def _channel_code_runs(
    rows: ContextRows,
    channel_id: ChannelId,
    *,
    before: int | None,
    limit: int,
) -> list[_CodeRunEntry]:
    found: list[_CodeRunEntry] = []
    scan_before = before
    inference_cache: dict[InferenceAddress, frozenset[ChannelId]] = {}
    subscription_cache: dict[SubscriptionId, tuple[bool, ChannelId | None]] = {}
    while len(found) <= limit:
        batch = rows.page(
            CODE_RUN_RECORD,
            RowPage(before=scan_before, limit=limit + 1, newest_first=True),
        )
        for number, record in batch:
            if _code_run_belongs_to_channel(
                rows, record, channel_id, inference_cache, subscription_cache
            ):
                found.append(
                    _CodeRunEntry(
                        number=number,
                        recorded_at=float(record.submitted_at),
                        record=record,
                    )
                )
        if len(batch) <= limit:
            break
        scan_before = batch[-1][0]
    return found[: limit + 1]


def _merge_activity_streams(
    messages: list[_MessageEntry],
    code_runs: list[_CodeRunEntry],
    *,
    limit: int,
    msg_before: int | None,
    run_before: int | None,
) -> _MergedPage:
    entries: list[_MergedEntry] = []
    m_idx = 0
    r_idx = 0
    next_msg_before = msg_before
    next_run_before = run_before
    while len(entries) < limit and (m_idx < len(messages) or r_idx < len(code_runs)):
        take_message = r_idx >= len(code_runs) or (
            m_idx < len(messages)
            and (messages[m_idx].recorded_at, messages[m_idx].number)
            >= (code_runs[r_idx].recorded_at, code_runs[r_idx].number)
        )
        if take_message:
            entry = messages[m_idx]
            entries.append(entry)
            next_msg_before = entry.number
            m_idx += 1
        else:
            entry = code_runs[r_idx]
            entries.append(entry)
            next_run_before = entry.number
            r_idx += 1
    has_more = m_idx < len(messages) or r_idx < len(code_runs)
    next_is_code_run = r_idx < len(code_runs) and (
        m_idx >= len(messages)
        or (code_runs[r_idx].recorded_at, code_runs[r_idx].number)
        > (messages[m_idx].recorded_at, messages[m_idx].number)
    )
    return _MergedPage(
        entries=tuple(entries),
        has_more=has_more,
        next_msg_before=next_msg_before,
        next_run_before=next_run_before,
        next_is_code_run=next_is_code_run,
    )


def _closed_group_durations(
    entries: tuple[_MergedEntry, ...],
    code_run_views: dict[int, DashboardCodeRunView],
    *,
    truncated_newer: bool,
    truncated_older: bool,
) -> dict[int, int | None]:
    """Total execution duration for each closed contiguous CodeRun group.

    Unknown (None) when the group crosses a page boundary or when any member
    is unmeasured or still queued/running.
    """

    durations: dict[int, int | None] = {}
    idx = 0
    while idx < len(entries):
        if not isinstance(entries[idx], _CodeRunEntry):
            idx += 1
            continue
        end = idx + 1
        while end < len(entries) and isinstance(entries[end], _CodeRunEntry):
            end += 1
        open_newer = idx == 0 and truncated_newer
        open_older = end == len(entries) and truncated_older
        duration: int | None = None
        if end - idx >= 2 and not open_newer and not open_older:
            members = [code_run_views[pos] for pos in range(idx, end)]
            if all(
                member.status not in _ACTIVE_STATUSES
                and member.execution_ms is not None
                for member in members
            ):
                duration = sum(
                    member.execution_ms
                    for member in members
                    if member.execution_ms is not None
                )
        for pos in range(idx, end):
            durations[pos] = duration
        idx = end
    return durations


def _activity_items(
    rows: ContextRows,
    merged: _MergedPage,
    *,
    truncated_newer: bool,
) -> list[DashboardChannelActivityItem]:
    raw_messages = tuple(
        entry.message for entry in merged.entries if isinstance(entry, _MessageEntry)
    )
    projected_messages = iter(message_views(rows, raw_messages))
    code_run_views = {
        pos: code_run_view(rows, code_run_fact(rows, entry.record))
        for pos, entry in enumerate(merged.entries)
        if isinstance(entry, _CodeRunEntry)
    }
    group_durations = _closed_group_durations(
        merged.entries,
        code_run_views,
        truncated_newer=truncated_newer,
        truncated_older=merged.next_is_code_run,
    )
    items: list[DashboardChannelActivityItem] = []
    for pos, entry in enumerate(merged.entries):
        match entry:
            case _MessageEntry(number=number, recorded_at=recorded_at):
                items.append(
                    DashboardChannelActivityItem(
                        kind=DashboardChannelActivityKind.MESSAGE,
                        order_key=number,
                        recorded_at=recorded_at,
                        message=next(projected_messages),
                    )
                )
            case _CodeRunEntry(number=number, recorded_at=recorded_at):
                items.append(
                    DashboardChannelActivityItem(
                        kind=DashboardChannelActivityKind.CODE_RUN,
                        order_key=number,
                        recorded_at=recorded_at,
                        code_run=code_run_views[pos],
                        group_duration_ms=group_durations[pos],
                    )
                )
    return items


def channel_activity_page(
    rows: ContextRows,
    context_id: ContextId,
    channel_id: ChannelId,
    *,
    limit: int,
    cursor: str | None,
) -> DashboardChannelActivityPage:
    if not 1 <= limit <= 200:
        raise ValueError("Activity page limit must be between 1 and 200")
    channel_reader(rows, channel_id)
    msg_before, run_before = decode_activity_cursor(cursor)
    msg_entries = [
        _MessageEntry(
            number=number,
            recorded_at=float(message.occurred_at),
            message=message,
        )
        for number, message in rows.page(
            MESSAGE,
            RowPage(
                lookup=("channel", str(channel_id)),
                before=msg_before,
                limit=limit + 1,
                newest_first=True,
            ),
        )
    ]
    run_entries = _channel_code_runs(rows, channel_id, before=run_before, limit=limit)
    merged = _merge_activity_streams(
        msg_entries,
        run_entries,
        limit=limit,
        msg_before=msg_before,
        run_before=run_before,
    )
    items = _activity_items(rows, merged, truncated_newer=cursor is not None)
    return DashboardChannelActivityPage(
        items=items,
        has_more=merged.has_more,
        next_cursor=encode_activity_cursor(
            merged.next_msg_before, merged.next_run_before
        )
        if merged.has_more
        else None,
        stream_cursor=encode_message_log_cursor(
            rows.position, context_id=context_id, channel_id=channel_id
        ),
    )


__all__ = [
    "channel_activity_page",
    "decode_activity_cursor",
    "encode_activity_cursor",
]
