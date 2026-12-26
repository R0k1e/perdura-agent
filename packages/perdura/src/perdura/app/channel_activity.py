"""Paged interleaved messages and CodeRuns for one conversation channel."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.plugin.events import MessageEventSource
from perdura.app.channel_views import channel_reader, message_views
from perdura.app.code_run_facts import listed_code_run_fact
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
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunOrigin,
    CodeRunRecord,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    INFERENCE,
    MESSAGE,
    OPERATION,
)
from perdura.kernel.context.settled_code import settlement_of
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    OperationId,
    SubscriptionId,
)

_ACTIVITY_CURSOR_PREFIX = "activity:v1:"
_CODE_RUN_SCAN_BUDGET = 1_000
_CODE_RUN_SCAN_BATCH_SIZE = 256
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


@dataclass(frozen=True, slots=True)
class _CodeRunScan:
    entries: tuple[_CodeRunEntry, ...]
    scan_stopped_early: bool
    frontier: tuple[float, int] | None
    exhausted_resume_before: int | None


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


def _carried_on_inference_id(
    rows: RowReader, input_name: str, input_body: object
) -> tuple[ChannelId | None, OperationId | None]:
    if input_name == CODE_RUN_SETTLED:
        try:
            settled = settlement_of(rows, input_body)
        except StoredRowInvalid as damage:
            # The Inference that ran the code still says which Channel it was for.
            record = rows.get(CODE_RUN_RECORD, damage.key)
            return None, None if record is None else record.inference_id
        reply_channel: ChannelId | None = None
        if settled.conversation_reply_to is not None:
            reply_msg = rows.get(MESSAGE, str(settled.conversation_reply_to))
            if reply_msg is not None:
                reply_channel = reply_msg.channel_id
        record = rows.get(CODE_RUN_RECORD, str(settled.claim.code_run_id))
        return reply_channel, None if record is None else record.inference_id
    if input_name == CODE_RUN_STILL_RUNNING:
        reminder = CodeRunStillRunning.model_validate(input_body)
        record = rows.get(CODE_RUN_RECORD, str(reminder.code_run_id))
        return None, None if record is None else record.inference_id
    if input_name == INFERENCE_CONTEXT_FULL:
        full = InferenceContextFull.model_validate(input_body)
        reply_channel = None
        if full.conversation_reply_to is not None:
            reply_msg = rows.get(MESSAGE, str(full.conversation_reply_to))
            if reply_msg is not None:
                reply_channel = reply_msg.channel_id
        return reply_channel, full.inference_origin.operation_id
    return None, None


def _inference_direct_channels_and_parents(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[set[ChannelId], list[OperationId]]:
    direct: set[ChannelId] = set()
    parents: list[OperationId] = []
    if admission.communication_origin is not None:
        direct.add(admission.communication_origin.channel_id)
    if admission.continued_from is not None:
        parents.append(admission.continued_from)
    input_ids = (admission.origin.input_message_id, *admission.additional_input_ids)
    for input_id in input_ids:
        entry = sound_input(rows, input_id)
        if entry is not None:
            if entry.channel_id is not None:
                direct.add(entry.channel_id)
                continue
            if entry.name in {
                CODE_RUN_SETTLED,
                CODE_RUN_STILL_RUNNING,
                INFERENCE_CONTEXT_FULL,
            }:
                reply_channel, earlier = _carried_on_inference_id(
                    rows, entry.name, entry.body
                )
                if reply_channel is not None:
                    direct.add(reply_channel)
                if earlier is not None:
                    parents.append(earlier)
                continue
        message = rows.get(MESSAGE, str(input_id))
        if message is not None:
            direct.add(message.channel_id)
    return direct, parents


def _inference_channels(
    rows: RowReader,
    inference_id: OperationId,
    cache: dict[OperationId, frozenset[ChannelId]],
) -> frozenset[ChannelId]:
    """Channels an Inference belongs to, reusing and filling `cache` for its chain.

    Nothing in the kernel bounds a productive carry-on chain (no_progress stops
    only unproductive streaks). We store the channel set nowhere new and stop
    at roots or cached ancestors, matching where v0.1.4 stopped in
    `packages/perdura/src/perdura/app/context_activity_queries.py:1054-1063`
    (`_original_invocation`).
    """

    cached = cache.get(inference_id)
    if cached is not None:
        return cached
    active: set[OperationId] = set()
    direct_by_id: dict[OperationId, set[ChannelId]] = {}
    parents_by_id: dict[OperationId, list[OperationId]] = {}
    stack: list[tuple[OperationId, bool]] = [(inference_id, False)]
    while stack:
        current_id, expanded = stack.pop()
        if current_id in cache:
            continue
        if expanded:
            channels = set(direct_by_id.pop(current_id, ()))
            for parent_id in parents_by_id.pop(current_id, ()):
                channels.update(cache.get(parent_id, ()))
            cache[current_id] = frozenset(channels)
            active.discard(current_id)
            continue
        if current_id in active:
            continue
        admission = rows.sound_row(INFERENCE, str(current_id))
        if admission is None or admission.maintenance:
            cache[current_id] = frozenset()
            continue
        active.add(current_id)
        direct, parents = _inference_direct_channels_and_parents(rows, admission)
        direct_by_id[current_id] = direct
        parents_by_id[current_id] = parents
        stack.append((current_id, True))
        for parent_id in parents:
            if parent_id not in cache and parent_id not in active:
                stack.append((parent_id, False))
    return cache.get(inference_id, frozenset())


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


def _message_code_run_id(
    context_id: ContextId, message: PostedCommunicationMessage
) -> str | None:
    if message.code_run_id is not None:
        return message.code_run_id
    if message.origin is not None and message.origin.context_id == context_id:
        return str(message.origin.step_id)
    return None


def _subscription_channel(
    rows: RowReader,
    subscription_id: SubscriptionId,
    cache: dict[SubscriptionId, ChannelId | None],
) -> ChannelId | None:
    """Channel named by a message-event subscription, or None for other sources."""

    if subscription_id in cache:
        return cache[subscription_id]
    subscription = sound_subscription(rows, subscription_id)
    source = None if subscription is None else subscription.subscription.source
    result = (
        ChannelId(source.channel)
        if isinstance(source, MessageEventSource) and source.channel is not None
        else None
    )
    cache[subscription_id] = result
    return result


def _code_run_belongs_to_channel(
    rows: RowReader,
    record: CodeRunRecord,
    channel_id: ChannelId,
    inference_cache: dict[OperationId, frozenset[ChannelId]],
    subscription_cache: dict[SubscriptionId, ChannelId | None],
    posted_run_ids: frozenset[str],
    prev_msg_at: float | None,
) -> bool:
    if record.origin is CodeRunOrigin.MAINTENANCE:
        return False
    # Only positive answers decide early: a timer or another-channel CodeRun
    # still belongs to this channel if it posted a message here.
    if (
        record.origin is CodeRunOrigin.SUBSCRIPTION
        and record.subscription_id is not None
        and _subscription_channel(rows, record.subscription_id, subscription_cache)
        == channel_id
    ):
        return True
    if record.inference_id is not None and channel_id in _inference_channels(
        rows, record.inference_id, inference_cache
    ):
        return True
    if str(record.code_run_id) in posted_run_ids:
        return True
    # Messages posted by CodeRuns carry code_run_id on the MESSAGE row, so page
    # messages cover every run that finished before the prior page's boundary.
    # Fall back to OPERATION rows only for a run still active across that boundary.
    if prev_msg_at is not None and (
        record.settled_at is None or float(record.settled_at) >= prev_msg_at
    ):
        return _code_run_posted_to_channel(rows, record, channel_id)
    return False


def _channel_code_runs(
    rows: ContextRows,
    channel_id: ChannelId,
    *,
    before: int | None,
    limit: int,
    msg_floor: tuple[float, int] | None,
    posted_run_ids: frozenset[str],
    prev_msg_at: float | None,
    scan_budget: int = _CODE_RUN_SCAN_BUDGET,
) -> _CodeRunScan:
    """Scan channel CodeRuns bounded by both the message floor and a fixed scan budget.

    `_CODE_RUN_SCAN_BUDGET` (1,000 rows) keeps one page request within a bounded
    number of SQLite reads (~5-25 ms on a sparse Context) while still filling a
    50-item page in a single request when background CodeRuns outnumber channel
    CodeRuns by an order of magnitude.
    """

    found: list[_CodeRunEntry] = []
    scan_before = before
    scanned = 0
    first_batch = True
    floor_resume_before: int | None = None
    last_scanned_number: int | None = None
    min_scanned_key: tuple[float, int] | None = None
    exhausted_table = False
    inference_cache: dict[OperationId, frozenset[ChannelId]] = {}
    subscription_cache: dict[SubscriptionId, ChannelId | None] = {}
    while len(found) <= limit and scanned < scan_budget:
        remaining = scan_budget - scanned
        batch_limit = min(
            limit + 1 if first_batch else _CODE_RUN_SCAN_BATCH_SIZE, remaining
        )
        first_batch = False
        batch = rows.page(
            CODE_RUN_RECORD,
            RowPage(before=scan_before, limit=batch_limit, newest_first=True),
        )
        if not batch:
            exhausted_table = True
            break
        for number, record in batch:
            entry_key = (float(record.submitted_at), number)
            if msg_floor is not None and entry_key < msg_floor:
                floor_resume_before = number + 1
                break
            scanned += 1
            last_scanned_number = number
            if min_scanned_key is None or entry_key < min_scanned_key:
                min_scanned_key = entry_key
            if _code_run_belongs_to_channel(
                rows,
                record,
                channel_id,
                inference_cache,
                subscription_cache,
                posted_run_ids,
                prev_msg_at,
            ):
                found.append(
                    _CodeRunEntry(
                        number=number,
                        recorded_at=entry_key[0],
                        record=record,
                    )
                )
                if len(found) > limit:
                    break
        if floor_resume_before is not None or len(found) > limit:
            break
        if len(batch) < batch_limit:
            exhausted_table = True
            break
        scan_before = batch[-1][0]

    if floor_resume_before is not None:
        return _CodeRunScan(
            entries=tuple(found),
            scan_stopped_early=False,
            frontier=None,
            exhausted_resume_before=floor_resume_before,
        )
    if len(found) > limit:
        return _CodeRunScan(
            entries=tuple(found[: limit + 1]),
            scan_stopped_early=False,
            frontier=None,
            exhausted_resume_before=last_scanned_number,
        )
    if exhausted_table or last_scanned_number is None:
        return _CodeRunScan(
            entries=tuple(found),
            scan_stopped_early=False,
            frontier=None,
            exhausted_resume_before=last_scanned_number,
        )
    older_exists = bool(
        rows.page(
            CODE_RUN_RECORD,
            RowPage(before=last_scanned_number, limit=1, newest_first=True),
        )
    )
    return _CodeRunScan(
        entries=tuple(found),
        scan_stopped_early=older_exists,
        frontier=min_scanned_key if older_exists else None,
        exhausted_resume_before=last_scanned_number,
    )


def _merge_activity_streams(
    messages: list[_MessageEntry],
    run_scan: _CodeRunScan,
    *,
    limit: int,
    msg_before: int | None,
    run_before: int | None,
) -> _MergedPage:
    code_runs = run_scan.entries
    frontier = run_scan.frontier
    entries: list[_MergedEntry] = []
    m_idx = 0
    r_idx = 0
    next_msg_before = msg_before
    while len(entries) < limit:
        message_eligible = m_idx < len(messages) and (
            frontier is None
            or (messages[m_idx].recorded_at, messages[m_idx].number) >= frontier
        )
        run_eligible = r_idx < len(code_runs)
        if not message_eligible and not run_eligible:
            break
        take_message = message_eligible and (
            not run_eligible
            or (messages[m_idx].recorded_at, messages[m_idx].number)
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
            r_idx += 1
    if r_idx < len(code_runs):
        next_run_before: int | None = code_runs[r_idx].number + 1
    elif run_scan.exhausted_resume_before is not None:
        next_run_before = run_scan.exhausted_resume_before
    else:
        next_run_before = run_before
    has_more = (
        m_idx < len(messages) or r_idx < len(code_runs) or run_scan.scan_stopped_early
    )
    if r_idx < len(code_runs):
        next_is_code_run = m_idx >= len(messages) or (
            (code_runs[r_idx].recorded_at, code_runs[r_idx].number)
            > (messages[m_idx].recorded_at, messages[m_idx].number)
        )
    elif run_scan.scan_stopped_early and frontier is not None:
        next_is_code_run = (
            m_idx >= len(messages)
            or (messages[m_idx].recorded_at, messages[m_idx].number) < frontier
        )
    else:
        next_is_code_run = False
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
        pos: code_run_view(rows, listed_code_run_fact(rows, entry.record))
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
    posted_ids = {
        run_id
        for entry in msg_entries
        if (run_id := _message_code_run_id(context_id, entry.message)) is not None
    }
    prev_msg_at: float | None = None
    if msg_before is not None:
        prev_batch = rows.page(
            MESSAGE,
            RowPage(
                lookup=("channel", str(channel_id)),
                after=msg_before - 1,
                limit=1,
                newest_first=False,
            ),
        )
        if prev_batch:
            prev_msg = prev_batch[0][1]
            prev_msg_at = float(prev_msg.occurred_at)
            prev_run_id = _message_code_run_id(context_id, prev_msg)
            if prev_run_id is not None:
                posted_ids.add(prev_run_id)
    msg_floor = (
        (msg_entries[-1].recorded_at, msg_entries[-1].number)
        if len(msg_entries) > limit
        else None
    )
    run_scan = _channel_code_runs(
        rows,
        channel_id,
        before=run_before,
        limit=limit,
        msg_floor=msg_floor,
        posted_run_ids=frozenset(posted_ids),
        prev_msg_at=prev_msg_at,
    )
    merged = _merge_activity_streams(
        msg_entries,
        run_scan,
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
