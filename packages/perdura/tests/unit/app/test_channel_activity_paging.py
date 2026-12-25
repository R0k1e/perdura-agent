"""Paged interleaved conversation activity over real Context rows."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.channel_runtime import ChannelRuntime
from helpers.context_store import CONTEXT
from helpers.conversation_rows import AGENT, PERSON
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from perdura.app.channel_use_cases import ChannelUseCases
from perdura.contracts.dashboard.channels import DashboardChannelActivityKind
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunStatus,
    DashboardCodeRunWakeKind,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.primitive.identities import EndpointId, MessageId, OccurredAt
from returns.result import Failure

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CHANNEL = operator_channel_id(CONTEXT)


@asynccontextmanager
async def _opened(
    tmp_path: Path,
) -> AsyncIterator[tuple[LivedContext, ChannelUseCases]]:
    context = await open_lived_context(tmp_path / "context.db")
    runtime = ChannelRuntime(context)
    try:
        yield context, ChannelUseCases(runtime)
    finally:
        await context.close()


def _message(
    sender: EndpointId, text: str, *, at: float, message_id: str
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        channel_id=_CHANNEL,
        message_id=MessageId(message_id),
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
        attachments=(),
        reply_to=None,
        origin=None,
        occurred_at=OccurredAt(at),
    )


_DEFAULT_COUNTS = StepNamespaceChangeCounts(variables=1, functions=0, handles=0)


def _code_run_rows(
    *,
    seq: int,
    submitted_at: float,
    execution_ms: int | None = 1500,
    origin: CodeRunOrigin = CodeRunOrigin.INFERENCE,
    title: str | None = None,
    head_call: str | None = "await work.create(...)",
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
    counts: StepNamespaceChangeCounts | None = _DEFAULT_COUNTS,
) -> tuple[CodeRunRecord, CodeRunSettlement]:
    code_run_id = CodeRunId(f"r{seq:012d}")
    submitted_id = MessageId(f"sub-{seq}")
    claim_id = MessageId(f"claim-{seq}")
    settled_id = MessageId(f"settled-{seq}")
    started_at = OccurredAt(submitted_at) if execution_ms is not None else None
    settled_at = (
        OccurredAt(submitted_at + execution_ms / 1000.0)
        if execution_ms is not None
        else OccurredAt(submitted_at)
    )
    record = CodeRunRecord(
        seq=seq,
        code_run_id=code_run_id,
        submitted_message_id=submitted_id,
        submitted_at=OccurredAt(submitted_at),
        origin=origin,
        title=title,
        claim_id=claim_id,
        started_at=started_at,
        settled_message_id=settled_id,
        settled_at=settled_at,
        head_call=head_call,
        namespace_change_counts=counts,
    )
    settlement = CodeRunSettlement(
        claim=CodeRunClaim(
            code_run_id=code_run_id,
            context_id=CONTEXT,
            claim_id=claim_id,
        ),
        outcome=outcome,
        detail="boom" if outcome is CodeRunOutcome.FAILED else "",
    )
    return record, settlement


async def test_activity_paging_preserves_commit_order_at_equal_timestamps(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        same_time = 1_700_000_100.0
        await context.store.step(
            lambda tx: tx.put(
                _message(PERSON, "Question", at=same_time, message_id="m-1"),
                *_code_run_rows(
                    seq=0,
                    submitted_at=same_time,
                    execution_ms=400,
                    title="Inspect input",
                ),
                _message(AGENT, "Middle reply", at=same_time, message_id="m-2"),
                *_code_run_rows(
                    seq=1,
                    submitted_at=same_time,
                    execution_ms=600,
                    title="Follow up",
                ),
            )
        )

        page_one = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=2, call_context=call_context()
            )
        ).unwrap()
        assert page_one.has_more is True
        assert page_one.next_cursor is not None
        assert page_one.activity is not None
        assert [
            item.code_run.title
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
            else item.message.message_id
            if item.message
            else None
            for item in page_one.activity
        ] == ["Follow up", "m-2"]

        page_two = (
            await channels.list_activity_page(
                CONTEXT,
                _CHANNEL,
                limit=2,
                cursor=page_one.next_cursor,
                call_context=call_context(),
            )
        ).unwrap()
        assert page_two.has_more is False
        assert page_two.next_cursor is None
        assert page_two.activity is not None
        assert [
            item.code_run.title
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
            else item.message.message_id
            if item.message
            else None
            for item in page_two.activity
        ] == ["Inspect input", "m-1"]

        oldest_first = [
            *reversed(page_two.activity),
            *reversed(page_one.activity),
        ]
        assert [item.order_key for item in oldest_first] == sorted(
            item.order_key for item in oldest_first
        )


async def test_activity_hides_maintenance_and_computes_complete_group_duration(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        await context.store.step(
            lambda tx: tx.put(
                _message(PERSON, "Start", at=10.0, message_id="m-start"),
                *_code_run_rows(
                    seq=0,
                    submitted_at=11.0,
                    execution_ms=400,
                    title="First step",
                ),
                *_code_run_rows(
                    seq=1,
                    submitted_at=12.0,
                    execution_ms=999,
                    origin=CodeRunOrigin.MAINTENANCE,
                    title="Compact context",
                ),
                *_code_run_rows(
                    seq=2,
                    submitted_at=13.0,
                    execution_ms=1600,
                    title="Second step",
                    outcome=CodeRunOutcome.FAILED,
                ),
                _message(AGENT, "Done", at=14.0, message_id="m-end"),
            )
        )

        page = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, call_context=call_context()
            )
        ).unwrap()
        assert page.has_more is False
        assert page.activity is not None
        code_items = [
            item
            for item in page.activity
            if item.kind is DashboardChannelActivityKind.CODE_RUN
        ]
        assert [item.code_run.title for item in code_items if item.code_run] == [
            "Second step",
            "First step",
        ]
        # Maintenance was excluded, so the two runs form one complete group of 400 + 1600 ms.
        assert [item.group_duration_ms for item in code_items] == [2000, 2000]
        assert code_items[0].code_run is not None
        assert code_items[0].code_run.status is DashboardCodeRunStatus.FAILED
        assert code_items[0].code_run.wake_kind is DashboardCodeRunWakeKind.CODE


async def test_activity_rejects_malformed_cursor(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (_context, channels):
        result = await channels.list_activity_page(
            CONTEXT,
            _CHANNEL,
            limit=10,
            cursor="not-a-cursor",
            call_context=call_context(),
        )
        assert isinstance(result, Failure)


async def test_activity_pages_2000_executions_without_scanning_whole_context(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        rows: list[PostedCommunicationMessage | CodeRunRecord | CodeRunSettlement] = [
            _message(PERSON, "Run a long batch", at=1.0, message_id="m-open")
        ]
        for index in range(2_000):
            rows.extend(
                _code_run_rows(
                    seq=index,
                    submitted_at=10.0 + index,
                    execution_ms=500,
                    title=f"Batch step {index}",
                    head_call="await process_chunk(i)",
                    counts=StepNamespaceChangeCounts(
                        variables=0, functions=0, handles=0
                    ),
                )
            )
        rows.append(_message(AGENT, "All 2000 done", at=5000.0, message_id="m-close"))
        await context.store.step(lambda tx: tx.put(*rows))

        t0 = time.perf_counter()
        first = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, call_context=call_context()
            )
        ).unwrap()
        first_ms = (time.perf_counter() - t0) * 1000.0

        assert first.activity is not None
        assert len(first.activity) == 50
        assert first.has_more is True
        assert first.next_cursor is not None
        assert first.activity[0].kind is DashboardChannelActivityKind.MESSAGE
        assert first.activity[0].message is not None
        assert first.activity[0].message.message_id == "m-close"
        # Group continues onto older pages, so server does not invent a partial duration.
        assert first.activity[1].group_duration_ms is None

        t1 = time.perf_counter()
        second = (
            await channels.list_activity_page(
                CONTEXT,
                _CHANNEL,
                limit=50,
                cursor=first.next_cursor,
                call_context=call_context(),
            )
        ).unwrap()
        second_ms = (time.perf_counter() - t1) * 1000.0

        assert second.activity is not None
        assert len(second.activity) == 50
        assert second.has_more is True
        assert second.activity[0].order_key < first.activity[-1].order_key
        assert second.activity[0].code_run is not None
        assert second.activity[0].code_run.number == 1950
        assert first_ms < 5000.0 and second_ms < 5000.0
