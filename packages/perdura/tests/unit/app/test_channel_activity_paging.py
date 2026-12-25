"""Paged interleaved conversation activity over real Context rows."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.channel_runtime import ChannelRuntime
from helpers.context_store import CONTEXT
from helpers.conversation_rows import AGENT, PERSON, channel_rows
from helpers.inbox_entries import inbox_entry
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    TimerEverySource,
)
from perdura.app.channel_activity import channel_activity_page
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
    CODE_RUN_SETTLED,
    CodeRunClaim,
    CodeRunId,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettled,
    CodeRunSettlement,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE, OPERATION
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SubscriptionId,
)
from returns.result import Failure

pytestmark = pytest.mark.anyio

_CHANNEL = operator_channel_id(CONTEXT)
_SIDE_CHANNEL = ChannelId("side-channel")
_DEFAULT_COUNTS = StepNamespaceChangeCounts(variables=1, functions=0, handles=0)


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
    sender: EndpointId,
    text: str,
    *,
    at: float,
    message_id: str,
    channel_id: ChannelId = _CHANNEL,
    code_run_id: str | None = None,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        channel_id=channel_id,
        message_id=MessageId(message_id),
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
        attachments=(),
        reply_to=None,
        origin=None,
        occurred_at=OccurredAt(at),
        code_run_id=code_run_id,
    )


def _channel_inference(
    operation_id: str,
    *,
    channel_id: ChannelId = _CHANNEL,
    input_message_id: str = "m-1",
) -> InferenceAdmission:
    return InferenceAdmission(
        context_id=CONTEXT,
        origin=ContextInferenceOrigin(
            operation_id=OperationId(operation_id),
            input_message_id=MessageId(input_message_id),
        ),
        admission_message_id=MessageId(f"adm-{operation_id}"),
        admitted_at=OccurredAt(1.0),
        request_message_id=MessageId(input_message_id),
        communication_origin=RunCommunicationOrigin(
            channel_id=channel_id,
            source_context_id=CONTEXT,
            message_id=MessageId(input_message_id),
        ),
        configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
        request_flags=RequestFlags(),
        permission_goal_epoch=0,
        goal_revision=0,
        responsible_endpoint_id=context_endpoint_id(CONTEXT),
        lifecycle=InferenceLifecycle(),
    )


def _code_run_rows(
    *,
    seq: int,
    submitted_at: float,
    inference_id: str | None = "inf-main",
    subscription_id: SubscriptionId | None = None,
    execution_ms: int | None = 1500,
    settled: bool = True,
    origin: CodeRunOrigin = CodeRunOrigin.INFERENCE,
    title: str | None = None,
    head_call: str | None = "await work.create(...)",
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
    counts: StepNamespaceChangeCounts | None = _DEFAULT_COUNTS,
) -> tuple[CodeRunRecord, ...]:
    code_run_id = CodeRunId(f"r{seq:012d}")
    submitted_id = MessageId(f"sub-{seq}")
    claim_id = MessageId(f"claim-{seq}")
    settled_id = MessageId(f"settled-{seq}") if settled else None
    started_at = (
        OccurredAt(submitted_at) if (execution_ms is not None or not settled) else None
    )
    settled_at = (
        None
        if not settled
        else OccurredAt(submitted_at + execution_ms / 1000.0)
        if execution_ms is not None
        else OccurredAt(submitted_at)
    )
    record = CodeRunRecord(
        seq=seq,
        code_run_id=code_run_id,
        submitted_message_id=submitted_id,
        submitted_at=OccurredAt(submitted_at),
        origin=origin,
        inference_id=None if inference_id is None else OperationId(inference_id),
        subscription_id=subscription_id,
        title=title,
        claim_id=claim_id,
        started_at=started_at,
        settled_message_id=settled_id,
        settled_at=settled_at,
        head_call=head_call,
        namespace_change_counts=counts if settled else None,
    )
    if not settled:
        return (record,)
    settlement = CodeRunSettlement(
        claim=CodeRunClaim(
            code_run_id=code_run_id,
            context_id=CONTEXT,
            claim_id=claim_id,
        ),
        outcome=outcome,
        detail="boom" if outcome is CodeRunOutcome.FAILED else "",
    )
    return (record, settlement)


async def test_activity_paging_preserves_commit_order_at_equal_timestamps(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        same_time = 1_700_000_100.0
        await context.store.step(
            lambda tx: tx.put(
                _channel_inference("inf-main", input_message_id="m-1"),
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
        assert [
            item.code_run.title
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
            else item.message.message_id
            if item.message
            else None
            for item in page_one.items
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
        assert [
            item.code_run.title
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
            else item.message.message_id
            if item.message
            else None
            for item in page_two.items
        ] == ["Inspect input", "m-1"]

        oldest_first = [*reversed(page_two.items), *reversed(page_one.items)]
        assert [item.order_key for item in oldest_first] == sorted(
            item.order_key for item in oldest_first
        )


async def test_activity_hides_maintenance_and_computes_complete_group_duration(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        await context.store.step(
            lambda tx: tx.put(
                _channel_inference("inf-main", input_message_id="m-start"),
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
        code_items = [
            item
            for item in page.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN
        ]
        assert [item.code_run.title for item in code_items if item.code_run] == [
            "Second step",
            "First step",
        ]
        assert [item.group_duration_ms for item in code_items] == [2000, 2000]
        assert code_items[0].code_run is not None
        assert code_items[0].code_run.status is DashboardCodeRunStatus.FAILED
        assert code_items[0].code_run.wake_kind is DashboardCodeRunWakeKind.MESSAGE


async def test_activity_group_duration_is_none_when_any_member_is_unmeasured_or_running(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        await context.store.step(
            lambda tx: tx.put(
                _channel_inference("inf-main", input_message_id="m-1"),
                _message(PERSON, "Group one", at=1.0, message_id="m-1"),
                *_code_run_rows(
                    seq=0, submitted_at=2.0, execution_ms=400, title="Measured"
                ),
                *_code_run_rows(
                    seq=1, submitted_at=3.0, execution_ms=None, title="Unmeasured"
                ),
                _message(AGENT, "Between", at=4.0, message_id="m-2"),
                *_code_run_rows(
                    seq=2, submitted_at=5.0, execution_ms=500, title="Done"
                ),
                *_code_run_rows(
                    seq=3,
                    submitted_at=6.0,
                    execution_ms=None,
                    settled=False,
                    title="Still running",
                ),
                _message(AGENT, "End", at=7.0, message_id="m-3"),
            )
        )

        page = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, call_context=call_context()
            )
        ).unwrap()
        code_items = [
            item
            for item in page.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN
        ]
        assert len(code_items) == 4
        # Neither group may report a partial sum when a member is unmeasured or active.
        assert [item.group_duration_ms for item in code_items] == [
            None,
            None,
            None,
            None,
        ]


async def test_activity_scopes_code_runs_to_one_channel_and_excludes_other_channels_and_subscriptions(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        await context.store.step(
            lambda tx: tx.put(
                *channel_rows(_SIDE_CHANNEL, AGENT, PERSON),
                timer_sub,
                _channel_inference(
                    "inf-a", channel_id=_CHANNEL, input_message_id="m-a1"
                ),
                _channel_inference(
                    "inf-b", channel_id=_SIDE_CHANNEL, input_message_id="m-b1"
                ),
                _message(
                    PERSON, "Ask A", at=10.0, message_id="m-a1", channel_id=_CHANNEL
                ),
                *_code_run_rows(
                    seq=0,
                    submitted_at=11.0,
                    inference_id="inf-a",
                    title="Work for channel A",
                ),
                _message(
                    PERSON,
                    "Ask B",
                    at=12.0,
                    message_id="m-b1",
                    channel_id=_SIDE_CHANNEL,
                ),
                *_code_run_rows(
                    seq=1,
                    submitted_at=13.0,
                    inference_id="inf-b",
                    title="Work for channel B",
                ),
                *_code_run_rows(
                    seq=2,
                    submitted_at=14.0,
                    inference_id=None,
                    subscription_id=timer_sub_id,
                    origin=CodeRunOrigin.SUBSCRIPTION,
                    title="Timer tick",
                ),
            )
        )

        page_a = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, call_context=call_context()
            )
        ).unwrap()
        page_b = (
            await channels.list_activity_page(
                CONTEXT, _SIDE_CHANNEL, limit=50, call_context=call_context()
            )
        ).unwrap()

        runs_a = [
            item.code_run.title
            for item in page_a.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
        ]
        runs_b = [
            item.code_run.title
            for item in page_b.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
        ]
        assert runs_a == ["Work for channel A"]
        assert runs_b == ["Work for channel B"]


async def test_activity_checks_operations_only_when_inference_or_subscription_did_not_decide(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, _channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        opening_inf = InferenceAdmission(
            context_id=CONTEXT,
            origin=ContextInferenceOrigin(
                operation_id=OperationId("inf-opening"),
                input_message_id=MessageId("opening-input"),
            ),
            admission_message_id=MessageId("adm-opening"),
            admitted_at=OccurredAt(1.0),
            request_message_id=MessageId("opening-input"),
            communication_origin=None,
            configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
            request_flags=RequestFlags(),
            permission_goal_epoch=0,
            goal_revision=0,
            responsible_endpoint_id=context_endpoint_id(CONTEXT),
            lifecycle=InferenceLifecycle(),
        )

        def _post_op(
            op_id: str, claim: str, message_id: str, at: float
        ) -> NativeOperationRecord:
            return NativeOperationRecord(
                operation_id=OperationId(op_id),
                context_id=CONTEXT,
                run_id=None,
                origin=CodeRunOperationOrigin(claim_message_id=MessageId(claim)),
                request=SyscallRequest(
                    name=SyscallName("communication.post_message"),
                    arguments={},
                    tool_name="me.dashboard.send",
                    result_authority=MessageAuthority.RUNTIME,
                ),
                request_message_id=MessageId(f"{op_id}-req"),
                requested_at=OccurredAt(at),
                deadline_at=None,
                phase=OperationPhase.SETTLED,
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(
                    value={}, committed_message_ids=(MessageId(message_id),)
                ),
                error=None,
                terminal_message_id=MessageId(f"{op_id}-term"),
                terminal_at=OccurredAt(at + 0.1),
                host_handle_source_operation_id=None,
            )

        rows: list[object] = [
            *channel_rows(_SIDE_CHANNEL, AGENT, PERSON),
            timer_sub,
            opening_inf,
            _channel_inference("inf-a", channel_id=_CHANNEL, input_message_id="m-a1"),
            _channel_inference(
                "inf-b", channel_id=_SIDE_CHANNEL, input_message_id="m-b1"
            ),
            _message(PERSON, "Ask A", at=10.0, message_id="m-a1", channel_id=_CHANNEL),
            _message(
                PERSON, "Ask B", at=10.5, message_id="m-b1", channel_id=_SIDE_CHANNEL
            ),
            *_code_run_rows(
                seq=0,
                submitted_at=11.0,
                inference_id="inf-a",
                title="Work for channel A",
            ),
            *(
                row
                for seq in range(1, 4)
                for row in _code_run_rows(
                    seq=seq,
                    submitted_at=11.0 + seq,
                    inference_id="inf-b",
                    title=f"Work for channel B {seq}",
                )
            ),
            *(
                row
                for seq in range(4, 7)
                for row in _code_run_rows(
                    seq=seq,
                    submitted_at=11.0 + seq,
                    inference_id=None,
                    subscription_id=timer_sub_id,
                    origin=CodeRunOrigin.SUBSCRIPTION,
                    title=f"Timer tick without post {seq}",
                )
            ),
            *_code_run_rows(
                seq=7,
                submitted_at=18.0,
                inference_id="inf-opening",
                title="Opening reply to channel A",
            ),
            _post_op("op-opening-send", "claim-7", "m-from-opening", 18.0),
            _message(
                AGENT,
                "Hello from opening",
                at=18.1,
                message_id="m-from-opening",
                channel_id=_CHANNEL,
                code_run_id=f"r{7:012d}",
            ),
            *_code_run_rows(
                seq=8,
                submitted_at=19.0,
                inference_id=None,
                subscription_id=timer_sub_id,
                origin=CodeRunOrigin.SUBSCRIPTION,
                title="Timer posting to channel A",
            ),
            _post_op("op-timer-send", "claim-8", "m-from-timer", 19.0),
            _message(
                AGENT,
                "Scheduled digest",
                at=19.1,
                message_id="m-from-timer",
                channel_id=_CHANNEL,
                code_run_id=f"r{8:012d}",
            ),
            *_code_run_rows(
                seq=9,
                submitted_at=20.0,
                inference_id="inf-b",
                title="Channel B work posting to channel A",
            ),
            _post_op("op-cross-send", "claim-9", "m-from-side", 20.0),
            _message(
                AGENT,
                "Cross-channel update",
                at=20.1,
                message_id="m-from-side",
                channel_id=_CHANNEL,
                code_run_id=f"r{9:012d}",
            ),
            *_code_run_rows(
                seq=10,
                submitted_at=21.0,
                inference_id=None,
                origin=CodeRunOrigin.MAINTENANCE,
                title="Maintenance run",
            ),
            _post_op("op-maint-send", "claim-10", "m-from-maint", 21.0),
            _message(
                AGENT,
                "Maintenance note",
                at=21.1,
                message_id="m-from-maint",
                channel_id=_CHANNEL,
                code_run_id=f"r{10:012d}",
            ),
        ]
        await context.store.step(lambda tx: tx.put(*rows))

        operation_claim_reads: list[str] = []

        class CountingRows:
            def __init__(self, inner: ContextRows) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def where(self, kind, lookup, value):
                if kind is OPERATION and lookup == "claim":
                    operation_claim_reads.append(value)
                return self._inner.where(kind, lookup, value)

        page_a = await context.read(
            lambda r: channel_activity_page(
                CountingRows(r),  # type: ignore[arg-type]
                CONTEXT,
                _CHANNEL,
                limit=50,
                cursor=None,
            )
        )
        page_b = await context.read(
            lambda r: channel_activity_page(
                r,
                CONTEXT,
                _SIDE_CHANNEL,
                limit=50,
                cursor=None,
            )
        )
        titles_a = [
            item.code_run.title
            for item in page_a.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
        ]
        titles_b = [
            item.code_run.title
            for item in page_b.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
        ]
        # Maintenance stays out; timer that posts here and channel B work that posts here are included.
        assert titles_a == [
            "Channel B work posting to channel A",
            "Timer posting to channel A",
            "Opening reply to channel A",
            "Work for channel A",
        ]
        # Work started in channel B that posted to channel A still appears in channel B too.
        assert "Channel B work posting to channel A" in titles_b
        # Membership for excluded timer and side-channel runs was decided without reading their operations.
        excluded_claims = {f"claim-{seq}" for seq in range(1, 7)}
        assert not (excluded_claims & set(operation_claim_reads))


async def test_activity_includes_posted_timer_run_across_page_boundary_without_reading_unrelated_ops(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, _channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        # Timer seq=0 starts at t=10.0, stays running until t=20.0, and posts m-late at t=19.0.
        # Page 1 (limit=2) emits m-late (t=19.0) and m-mid (t=18.0), so m-late is above msg_before on Page 2.
        # Timer seq=1 runs at t=11.0..11.1 (< 18.0) with 5 operations, none posting to _CHANNEL.
        straddling_record = CodeRunRecord(
            code_run_id=CodeRunId("cr-0"),
            seq=0,
            submitted_message_id=MessageId("sub-0"),
            origin=CodeRunOrigin.SUBSCRIPTION,
            subscription_id=timer_sub_id,
            claim_id=MessageId("claim-0"),
            title="Long timer posting to channel",
            head_call="send()",
            submitted_at=OccurredAt(10.0),
            started_at=OccurredAt(10.0),
            settled_at=OccurredAt(20.0),
            settled_message_id=MessageId("settled-0"),
            namespace_change_counts=_DEFAULT_COUNTS,
        )
        straddling_settlement = CodeRunSettlement(
            claim=CodeRunClaim(
                code_run_id=CodeRunId("cr-0"),
                context_id=CONTEXT,
                claim_id=MessageId("claim-0"),
            ),
            outcome=CodeRunOutcome.SUCCEEDED,
        )
        straddling_op = NativeOperationRecord(
            operation_id=OperationId("op-straddle"),
            context_id=CONTEXT,
            run_id=None,
            origin=CodeRunOperationOrigin(claim_message_id=MessageId("claim-0")),
            request=SyscallRequest(
                name=SyscallName("communication.post_message"),
                arguments={},
                tool_name="me.dashboard.send",
                result_authority=MessageAuthority.RUNTIME,
            ),
            request_message_id=MessageId("op-straddle-req"),
            requested_at=OccurredAt(19.0),
            deadline_at=None,
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(
                value={}, committed_message_ids=(MessageId("m-late"),)
            ),
            error=None,
            terminal_message_id=MessageId("op-straddle-term"),
            terminal_at=OccurredAt(19.1),
            host_handle_source_operation_id=None,
        )
        unrelated_ops = [
            NativeOperationRecord(
                operation_id=OperationId(f"op-unrelated-{idx}"),
                context_id=CONTEXT,
                run_id=None,
                origin=CodeRunOperationOrigin(claim_message_id=MessageId("claim-1")),
                request=SyscallRequest(
                    name=SyscallName("work.list"),
                    arguments={},
                    tool_name="work.list",
                    result_authority=MessageAuthority.RUNTIME,
                ),
                request_message_id=MessageId(f"op-unrelated-req-{idx}"),
                requested_at=OccurredAt(11.0 + idx * 0.01),
                deadline_at=None,
                phase=OperationPhase.SETTLED,
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value={}),
                error=None,
                terminal_message_id=MessageId(f"op-unrelated-term-{idx}"),
                terminal_at=OccurredAt(11.0 + idx * 0.01 + 0.005),
                host_handle_source_operation_id=None,
            )
            for idx in range(5)
        ]
        await context.store.step(
            lambda tx: tx.put(
                timer_sub,
                _message(PERSON, "Start", at=1.0, message_id="m-start"),
                straddling_record,
                straddling_settlement,
                straddling_op,
                *_code_run_rows(
                    seq=1,
                    submitted_at=11.0,
                    inference_id=None,
                    subscription_id=timer_sub_id,
                    origin=CodeRunOrigin.SUBSCRIPTION,
                    title="Short timer with unrelated ops",
                ),
                *unrelated_ops,
                _message(PERSON, "Mid", at=18.0, message_id="m-mid"),
                _message(
                    AGENT,
                    "Late timer post",
                    at=19.0,
                    message_id="m-late",
                    code_run_id="cr-0",
                ),
            )
        )

        page_one = await context.read(
            lambda r: channel_activity_page(r, CONTEXT, _CHANNEL, limit=2, cursor=None)
        )
        assert [
            item.message.message_id
            for item in page_one.items
            if item.kind is DashboardChannelActivityKind.MESSAGE and item.message
        ] == [MessageId("m-late"), MessageId("m-mid")]
        assert page_one.has_more is True
        assert page_one.next_cursor is not None

        page_two_op_reads: list[str] = []

        class CountingRows:
            def __init__(self, inner: ContextRows) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def where(self, kind, lookup, value):
                if kind is OPERATION and lookup == "claim":
                    page_two_op_reads.append(value)
                return self._inner.where(kind, lookup, value)

        page_two = await context.read(
            lambda r: channel_activity_page(
                CountingRows(r),  # type: ignore[arg-type]
                CONTEXT,
                _CHANNEL,
                limit=5,
                cursor=page_one.next_cursor,
            )
        )
        assert [
            (
                item.kind.value,
                item.code_run.title
                if item.code_run
                else item.message.message_id
                if item.message
                else None,
            )
            for item in page_two.items
        ] == [
            ("code_run", "Long timer posting to channel"),
            ("message", MessageId("m-start")),
        ]
        # Short timer settled before msg_before (11.1 < 18.0), so its 5 operations were never read.
        assert "claim-1" not in page_two_op_reads


async def test_activity_reuses_cached_ancestor_channels_across_inference_chain(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, _channels):
        rows: list[object] = [
            _message(PERSON, "Start chain", at=1.0, message_id="m-0"),
            _channel_inference("inf-0", channel_id=_CHANNEL, input_message_id="m-0"),
            *_code_run_rows(
                seq=0,
                submitted_at=10.0,
                inference_id="inf-0",
                title="Chain step 0",
            ),
        ]
        for k in range(1, 60):
            prev_code_run_id = CodeRunId(f"r{k - 1:012d}")
            prev_settled_id = MessageId(f"settled-{k - 1}")
            settlement_body = CodeRunSettled(code_run_id=prev_code_run_id).model_dump(
                mode="json"
            )
            rows.append(
                inbox_entry(
                    prev_settled_id,
                    source_context_id=CONTEXT,
                    position=LogPosition(k),
                    name=str(CODE_RUN_SETTLED),
                    payload=settlement_body,
                )
            )
            rows.append(
                InferenceAdmission(
                    context_id=CONTEXT,
                    origin=ContextInferenceOrigin(
                        operation_id=OperationId(f"inf-{k}"),
                        input_message_id=prev_settled_id,
                    ),
                    admission_message_id=MessageId(f"adm-inf-{k}"),
                    admitted_at=OccurredAt(10.0 + k - 0.1),
                    request_message_id=prev_settled_id,
                    communication_origin=None,
                    configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
                    request_flags=RequestFlags(),
                    permission_goal_epoch=0,
                    goal_revision=0,
                    responsible_endpoint_id=context_endpoint_id(CONTEXT),
                    lifecycle=InferenceLifecycle(),
                )
            )
            rows.extend(
                _code_run_rows(
                    seq=k,
                    submitted_at=10.0 + k,
                    inference_id=f"inf-{k}",
                    title=f"Chain step {k}",
                )
            )
        await context.store.step(lambda tx: tx.put(*rows))

        inference_reads: list[str] = []

        class CountingRows:
            def __init__(self, inner: ContextRows) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def get(self, kind, *key):
                if kind is INFERENCE:
                    inference_reads.append(str(key))
                return self._inner.get(kind, *key)

        page = await context.read(
            lambda r: channel_activity_page(
                CountingRows(r),  # type: ignore[arg-type]
                CONTEXT,
                _CHANNEL,
                limit=20,
                cursor=None,
            )
        )
        assert len(page.items) == 20
        assert page.has_more is True
        # Each of the 60 Inferences in the chain is read once during channel resolution
        # plus at most once per projected page item (20); never O(limit * depth) (~1,000+).
        assert len(inference_reads) <= 100


async def test_activity_stops_code_run_scan_at_message_floor(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (context, channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        rows: list[object] = [
            timer_sub,
            _channel_inference("inf-main", channel_id=_CHANNEL, input_message_id="m-0"),
            _message(PERSON, "Opening", at=1.0, message_id="m-0"),
        ]
        # 50 older timer CodeRuns (t=10..59) plus 1 matching older CodeRun at t=5.0.
        rows.extend(
            _code_run_rows(
                seq=0,
                submitted_at=5.0,
                inference_id="inf-main",
                title="Older channel work",
            )
        )
        for seq in range(1, 51):
            rows.extend(
                _code_run_rows(
                    seq=seq,
                    submitted_at=10.0 + seq,
                    inference_id=None,
                    subscription_id=timer_sub_id,
                    origin=CodeRunOrigin.SUBSCRIPTION,
                    title=f"Timer {seq}",
                )
            )
        # 12 newer messages (t=100..111).
        for idx in range(1, 13):
            rows.append(
                _message(PERSON, f"Msg {idx}", at=100.0 + idx, message_id=f"m-{idx}")
            )
        await context.store.step(lambda tx: tx.put(*rows))

        scanned_run_batches: list[int] = []

        class CountingRows:
            def __init__(self, inner: ContextRows) -> None:
                self._inner = inner

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def page(self, kind, page):
                result = self._inner.page(kind, page)
                if kind is CODE_RUN_RECORD:
                    scanned_run_batches.append(len(result))
                return result

        first = await context.read(
            lambda r: channel_activity_page(
                CountingRows(r),  # type: ignore[arg-type]
                CONTEXT,
                _CHANNEL,
                limit=5,
                cursor=None,
            )
        )
        assert len(first.items) == 5
        assert first.has_more is True
        # Message floor stops after the first CodeRun batch (<= 6 rows), never scanning all 51.
        assert sum(scanned_run_batches) <= 6

        # Walking every page collects all 13 messages + the 1 older channel CodeRun with no skips or doubles.
        collected: list[str] = []
        cursor: str | None = None
        while True:
            page = (
                await channels.list_activity_page(
                    CONTEXT,
                    _CHANNEL,
                    limit=5,
                    cursor=cursor,
                    call_context=call_context(),
                )
            ).unwrap()
            for item in page.items:
                if item.kind is DashboardChannelActivityKind.MESSAGE and item.message:
                    collected.append(f"msg:{item.message.message_id}")
                elif (
                    item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
                ):
                    collected.append(f"run:{item.code_run.title}")
            if not page.has_more:
                break
            assert page.next_cursor is not None
            cursor = page.next_cursor
        expected = [
            *(f"msg:m-{idx}" for idx in range(12, 0, -1)),
            "run:Older channel work",
            "msg:m-0",
        ]
        assert collected == expected


async def test_activity_bounds_code_run_scan_budget_and_preserves_border_items(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        # 2,500 CodeRuns: top 1,000 (seq 2499..1500) contain 0 matches in the first test window
        # except we put matches right at the scan borders: seq 1500 (on border), 1499 (just past),
        # 500 (second border), 499 (just past). Also a message right between 1500 and 1499.
        matching_seqs = {1500, 1499, 500, 499}
        await context.store.step(
            lambda tx: tx.put(
                timer_sub,
                _channel_inference(
                    "inf-main", channel_id=_CHANNEL, input_message_id="m-0"
                ),
                _message(PERSON, "Start", at=1.0, message_id="m-0"),
                _message(PERSON, "Border msg", at=10.0 + 1499.5, message_id="m-border"),
            )
        )
        for start in range(0, 2_500, 500):
            batch: list[object] = []
            for seq in range(start, start + 500):
                if seq in matching_seqs:
                    batch.extend(
                        _code_run_rows(
                            seq=seq,
                            submitted_at=10.0 + seq,
                            inference_id="inf-main",
                            title=f"Match {seq}",
                        )
                    )
                else:
                    batch.extend(
                        _code_run_rows(
                            seq=seq,
                            submitted_at=10.0 + seq,
                            inference_id=None,
                            subscription_id=timer_sub_id,
                            origin=CodeRunOrigin.SUBSCRIPTION,
                            title=f"Timer {seq}",
                        )
                    )
            await context.store.step(lambda tx, b=batch: tx.put(*b))

        # Page 1 scans at most 1,000 CodeRuns (seq 2499..1500): finds only Match 1500,
        # holds m-border (t=1509.5 < t(1500)=1510.0) for the next page, and returns has_more=True.
        first = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, cursor=None, call_context=call_context()
            )
        ).unwrap()
        assert first.has_more is True
        assert first.next_cursor is not None
        assert [
            item.code_run.title
            for item in first.items
            if item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
        ] == ["Match 1500"]

        # Walking every page to exhaustion returns every item in exact order with no skips or doubles.
        collected: list[str] = []
        cursor: str | None = None
        pages_read = 0
        while True:
            page = (
                await channels.list_activity_page(
                    CONTEXT,
                    _CHANNEL,
                    limit=50,
                    cursor=cursor,
                    call_context=call_context(),
                )
            ).unwrap()
            pages_read += 1
            for item in page.items:
                if item.kind is DashboardChannelActivityKind.MESSAGE and item.message:
                    collected.append(f"msg:{item.message.message_id}")
                elif (
                    item.kind is DashboardChannelActivityKind.CODE_RUN and item.code_run
                ):
                    collected.append(f"run:{item.code_run.title}")
            if not page.has_more:
                break
            assert page.next_cursor is not None
            cursor = page.next_cursor
        assert pages_read == 3
        assert collected == [
            "run:Match 1500",
            "msg:m-border",
            "run:Match 1499",
            "run:Match 500",
            "run:Match 499",
            "msg:m-0",
        ]


async def test_activity_returns_empty_page_with_has_more_when_scan_window_has_no_matches(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (context, channels):
        timer_sub_id = SubscriptionId("sub-timer")
        timer_sub = EventSubscriptionRecord(
            subscription=EventSubscription(
                subscription_id=timer_sub_id,
                owner_context_id=CONTEXT,
                source=TimerEverySource(seconds=60),
                filesystem_source=None,
                action=EventFunctionAction(
                    name="on_tick", code="async def on_tick(event): return None"
                ),
                origin=EventSubscriptionOrigin.AGENT,
            ),
            registered_message_id=MessageId("sub-reg"),
            registered_at=OccurredAt(1.0),
        )
        await context.store.step(
            lambda tx: tx.put(
                timer_sub,
                _channel_inference(
                    "inf-main", channel_id=_CHANNEL, input_message_id="m-0"
                ),
                _message(PERSON, "Start", at=1.0, message_id="m-0"),
                *_code_run_rows(
                    seq=0,
                    submitted_at=10.0,
                    inference_id="inf-main",
                    title="Deep match",
                ),
            )
        )
        for start in range(1, 1_201, 400):
            batch: list[object] = []
            for seq in range(start, start + 400):
                batch.extend(
                    _code_run_rows(
                        seq=seq,
                        submitted_at=10.0 + seq,
                        inference_id=None,
                        subscription_id=timer_sub_id,
                        origin=CodeRunOrigin.SUBSCRIPTION,
                        title=f"Timer {seq}",
                    )
                )
            await context.store.step(lambda tx, b=batch: tx.put(*b))

        first = (
            await channels.list_activity_page(
                CONTEXT, _CHANNEL, limit=50, cursor=None, call_context=call_context()
            )
        ).unwrap()
        assert first.items == []
        assert first.has_more is True
        assert first.next_cursor is not None

        second = (
            await channels.list_activity_page(
                CONTEXT,
                _CHANNEL,
                limit=50,
                cursor=first.next_cursor,
                call_context=call_context(),
            )
        ).unwrap()
        assert second.has_more is False
        assert [
            (
                item.kind.value,
                item.code_run.title
                if item.code_run
                else item.message.message_id
                if item.message
                else None,
            )
            for item in second.items
        ] == [("code_run", "Deep match"), ("message", "m-0")]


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
        rows: list[object] = [
            _channel_inference("inf-main", input_message_id="m-open"),
            _message(PERSON, "Run a long batch", at=1.0, message_id="m-open"),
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

        assert len(first.items) == 50
        assert first.has_more is True
        assert first.next_cursor is not None
        assert first.items[0].kind is DashboardChannelActivityKind.MESSAGE
        assert first.items[0].message is not None
        assert first.items[0].message.message_id == "m-close"
        assert first.items[1].group_duration_ms is None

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

        assert len(second.items) == 50
        assert second.has_more is True
        assert second.items[0].order_key < first.items[-1].order_key
        assert second.items[0].code_run is not None
        assert second.items[0].code_run.number == 1950
        assert first_ms < 5000.0 and second_ms < 5000.0
