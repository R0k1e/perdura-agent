"""Dashboard and API queries over a bounded Context read the store, not its history.

Personal leaves a card nobody answers, sends a file with an alert, and posts
more Messages than its current view holds per Channel, while a child it
delegated to posts as many on the Channel they share; the person replies to
the oldest log entry. After a restart the Context opens bounded. Its Channel
lists and history pages, reply thread, search, receipts, directory row and
attention are answered from the current view and paged store reads, with no
history load, and each answer equals what the complete state gives once the
history is loaded. After another restart an inference on the bounded Context
materializes the file only its history names.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    configure_local_provider,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.plugin.endpoint import CONTEXT_ENDPOINT_ROOT, context_endpoint_id
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.channel_use_cases import reader_endpoints
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.app.stored_message_views import (
    agent_endpoints,
    read_through,
    readers_channels,
    stored_attention_facts,
    stored_channel_attention,
    stored_delivered,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.communication.attention_queries import (
    attention_by_channel,
    delivered_messages_for_reader,
    pending_requests_for_reader,
    stored_pending_requests,
    stored_unread_alerts,
    unread_alerts_for_reader,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import messages_for_channel
from perdura.kernel.communication.reply_queries import (
    reply_descendant_counts,
    reply_thread_for_channel,
    stored_reply_counts,
    stored_reply_thread,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.held_messages import RECENT_MESSAGES_PER_CHANNEL
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    PrincipalId,
    RequestId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_POSTED = RECENT_MESSAGES_PER_CHANNEL + 5
_REPORT = "report.md"
# Personal leaves a card nobody answers, sends a file with an alert, hands a
# child a task on their own Channel, and posts its log meanwhile.
_POST_THE_LOG = execute_python_turn(
    "Asking, sending the report, delegating and posting the log.",
    "me.dashboard.request_confirmation('Keep the log?', body='Keep it?')\n"
    f"report = me.agentdir / {_REPORT!r}\n"
    "report.write_text('# Log')\n"
    "await me.dashboard.send('The report is ready', files=[report], alert=True)\n"
    "helper = await workspace.open('Keep the side log')\n"
    "item = await helper.delegate('side-' + 'log')\n"
    f"for index in range({_POSTED}):\n"
    "    await me.dashboard.send(f'log entry {index}')\n"
    "await item\n" + return_expression(),
)
# The child posts its own log on the Channel it shares with Personal.
_SIDE_LOG = (
    f"for index in range({_POSTED}):\n"
    "    await me.parent.send(f'side entry {index}')\n"
    "await item.complete(result='logged')"
)
# Personal takes each of its child's Messages in an inference of its own.
_NOTED = ("Noted.",) * (2 * _POSTED)
_ENDED = frozenset(
    {InferencePhase.SUCCEEDED, InferencePhase.FAILED, InferencePhase.CANCELLED}
)
_CALL = BoundaryCallContext(
    request_id=RequestId("bounded-queries"),
    principal_id=PrincipalId("operator"),
    source_plane=BoundarySourcePlane.DASHBOARD,
    capabilities=frozenset(),
    trace_context=BoundaryTraceContext(),
)


def _idle(state: ContextView) -> bool:
    """Every inference ended, nothing waits to be taken, every send settled."""

    return (
        bool(state.inferences)
        and all(
            admission.lifecycle is not None and admission.lifecycle.phase in _ENDED
            for admission in state.inferences
        )
        and not state.open_code_runs
        and not state.running_code
        and not state.open_sends
    )


def _took(state: ContextView, message_id: MessageId) -> bool:
    """Whether an inference that took this Message as input has ended.

    An input that another Context sent has an id of its own here, and an
    inference that takes several inputs at once names them by it.
    """

    received = state.received_as(message_id)
    return any(
        (
            admission.origin.input_message_id == message_id
            or admission.request_message_id == message_id
            or message_id in admission.additional_input_ids
            or received in admission.additional_input_ids
        )
        and admission.lifecycle is not None
        and admission.lifecycle.phase in _ENDED
        for admission in state.inferences
    )


def _side_channel(state: ContextView) -> tuple[ChannelId, ContextId]:
    """The Channel Personal shares with its child, and the child."""

    operator = operator_channel_id(state.record.context_id)
    (channel,) = (
        item.definition.channel_id
        for item in state.channels
        if item.definition.channel_id != operator
    )
    own = context_endpoint_id(state.record.context_id)
    (child,) = (
        membership.endpoint_id
        for membership in state.memberships
        if membership.channel_id == channel
        and membership.endpoint_id != own
        and str(membership.endpoint_id).startswith(CONTEXT_ENDPOINT_ROOT)
    )
    return channel, ContextId(str(child).removeprefix(CONTEXT_ENDPOINT_ROOT))


def _report_copies(root: Path) -> list[Path]:
    """The report's materialized attachment files under the instance."""

    return [path for path in root.rglob(_REPORT) if "attachments" in path.parts]


# What a receipt measures up to the moment it is read.
_READ_CLOCK = frozenset({"observed_at", "elapsed_seconds", "waiting_on_person_seconds"})


def _unclocked(value: object) -> object:
    """A view without what it measures up to the time it was read at."""

    if isinstance(value, dict):
        return {
            key: _unclocked(item)
            for key, item in value.items()
            if key not in _READ_CLOCK
        }
    if isinstance(value, list):
        return [_unclocked(item) for item in value]
    return value


def _differences(held: object, complete: object, at: str = "") -> list[str]:
    """Where two answers part, by path."""

    if isinstance(held, dict) and isinstance(complete, dict):
        return [
            difference
            for key in sorted({*held, *complete}, key=str)
            for difference in _differences(
                held.get(key), complete.get(key), f"{at}.{key}"
            )
        ]
    if (
        isinstance(held, list)
        and isinstance(complete, list)
        and len(held) == len(complete)
    ):
        return [
            difference
            for index, pair in enumerate(zip(held, complete, strict=True))
            for difference in _differences(*pair, f"{at}[{index}]")
        ]
    return [] if held == complete else [f"{at}: {held!r} != {complete!r}"]


async def _answers(
    host: LaneHost,
    context: ContextId,
    channels: tuple[ChannelId, ...],
    oldest: MessageId,
) -> dict:
    """What the Channel, search and receipt queries answer for the Context."""

    services = host_server_state(host.app).services
    listed = await services.channels.list_channels(context, call_context=_CALL)
    assert isinstance(listed, Success), listed
    pages = []
    # The person pages the Channels they are a member of; the one Personal
    # shares with its child is read below through the store's pages.
    for channel in channels[:1]:
        cursor: MessageId | None = None
        while True:
            page = await services.channels.list_messages(
                context, channel, limit=25, cursor=cursor, call_context=_CALL
            )
            assert isinstance(page, Success), page
            body = page.unwrap()
            pages.append(
                [message.model_dump(mode="json") for message in body.messages]
                + [body.has_more, body.next_cursor]
            )
            if not body.has_more:
                break
            cursor = body.next_cursor
    filtered = await services.channels.list_messages(
        context,
        channels[0],
        limit=5,
        cursor=None,
        kind=MessageContentKind.INTERACTION_REQUEST.value,
        call_context=_CALL,
    )
    assert isinstance(filtered, Success), filtered
    thread = await services.channels.get_reply_thread(
        context, channels[0], anchor=oldest, limit=10, cursor=None, call_context=_CALL
    )
    assert isinstance(thread, Success), thread
    found = [
        await services.search.search(_CALL, query)
        for query in ("log entry 1", "side entry 1")
    ]
    assert all(isinstance(item, Success) for item in found), found
    period = await services.contexts.read(
        _CALL, services.contexts.queries.receipts_period, since=0.0, until=4102444800.0
    )
    assert isinstance(period, Success), period
    receipts = await services.contexts.read(
        _CALL, services.contexts.queries.workspace_receipts, context, include_open=True
    )
    assert isinstance(receipts, Success), receipts
    return {
        "channels": [item.model_dump(mode="json") for item in listed.unwrap()],
        "pages": pages,
        "requests": filtered.unwrap().model_dump(mode="json"),
        "thread": thread.unwrap().model_dump(mode="json"),
        "search": [
            [hit.model_dump(mode="json") for hit in item.unwrap().messages]
            for item in found
        ],
        "period": _unclocked(period.unwrap().model_dump(mode="json")),
        "receipts": _unclocked(receipts.unwrap().model_dump(mode="json")),
    }


async def _receipts(host: LaneHost, context: ContextId) -> object:
    """A workspace's receipts.

    Opening one item's receipt reads its whole activity record, its history,
    so only the list is read over the current view.
    """

    contexts = host_server_state(host.app).services.contexts
    listed = await contexts.read(
        _CALL, contexts.queries.workspace_receipts, context, include_open=True
    )
    assert isinstance(listed, Success), listed
    view = listed.unwrap()
    assert view.items, "the workspace lists its delegated item"
    return _unclocked(view.model_dump(mode="json"))


async def _directory_row(host: LaneHost, context: ContextId) -> dict:
    directory = await host_server_state(host.app).services.contexts.read(
        _CALL, host_server_state(host.app).services.contexts.queries.directory
    )
    assert isinstance(directory, Success), directory
    (row,) = (item for item in directory.unwrap().items if item.context_id == context)
    return row.model_dump(mode="json")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent scripts post a log, a file and a child's log, and the test restarts the Host to query them without dependency acquisition.",
)
async def test_queries_over_a_bounded_context_page_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(
        _POST_THE_LOG, *_NOTED, tasks={"side-log": _SIDE_LOG}
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, "Post the log")
            observed = host_server_state(host.app)
            posted = await wait_for_context_state(
                observed,
                context_id=personal_id,
                predicate=lambda state: any(
                    isinstance(message.content, TextMessageContent)
                    and message.content.text == f"side entry {_POSTED - 1}"
                    for message in state.recent_messages
                ),
                what="the child's log to reach Personal",
            )
            (last_side,) = (
                message.message_id
                for message in posted.recent_messages
                if isinstance(message.content, TextMessageContent)
                and message.content.text == f"side entry {_POSTED - 1}"
            )
            posted = await wait_for_context_state(
                observed,
                context_id=personal_id,
                predicate=lambda state: _took(state, last_side) and _idle(state),
                what="Personal to take its child's log and go idle",
            )
            side, child = _side_channel(posted)
            await wait_for_context_state(
                observed,
                context_id=str(child),
                predicate=_idle,
                what="the child to finish its task",
            )
            posted = await wait_for_context_state(
                observed, context_id=personal_id, predicate=_idle, what="idle"
            )
            oldest = next(
                message
                for message in posted.messages
                if isinstance(message.content, TextMessageContent)
                and message.content.text == "log entry 0"
            )
            (sent,) = (message for message in posted.messages if message.attachments)
            channel = operator_channel_id(ContextId(personal_id))
            replied = await host.http.post(
                f"/api/v1/contexts/{personal_id}/channels/{channel}/messages",
                json={
                    "message": "About the first entry",
                    "reply_to_message_id": str(oldest.message_id),
                },
                headers=headers("reply-old", "reply-old"),
            )
            assert replied.status_code == 200, replied.text
            reply = MessageId(str(replied.json()["message_id"]))
            await wait_for_context_state(
                observed,
                context_id=personal_id,
                predicate=lambda state: _took(state, reply) and _idle(state),
                what="Personal to read the reply and go idle",
            )
            context = ContextId(personal_id)
            said = await _answers(host, context, (channel, side), oldest.message_id)
            said_of_child = await _receipts(host, child)
            said_in_directory = await _directory_row(host, context)
    (report,) = _report_copies(root)
    report.unlink()

    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(personal_id)
            current = await runtime.current(context)
            assert isinstance(current, CurrentContextState)
            assert not current.communication.is_complete
            assert runtime.contexts.history_loads(context) == 0
            channels = (channel, side)

            held = await _answers(host, context, channels, oldest.message_id)
            # The child's Channel with Personal holds more than its view does.
            child_current = await runtime.current(child)
            assert isinstance(child_current, CurrentContextState)
            assert not child_current.communication.is_complete
            held_child = await _receipts(host, child)
            assert runtime.contexts.history_loads(child) == 0
            held_row = await _directory_row(host, context)
            # A restart changes no answer.
            assert not _differences(said, held), _differences(said, held)
            assert held_child == said_of_child
            assert not _differences(said_in_directory, held_row), _differences(
                said_in_directory, held_row
            )
            reads = await runtime.contexts.stored_messages(
                context, through=current.communication.message_count
            )
            readers = reader_endpoints(current)
            facts = await stored_attention_facts(reads, current, readers)
            pending = stored_pending_requests(facts)
            stored = {
                "attention": await stored_channel_attention(reads, facts, pending),
                "pending": pending,
                "alerts": stored_unread_alerts(facts),
                "delivered": await stored_delivered(reads, current, readers),
                "counts": {
                    item: stored_reply_counts(await reads.reply_edges(item))
                    for item in channels
                },
                "thread": stored_reply_thread(
                    await reads.reply_edges(channel), oldest.message_id, limit=10
                ),
                "exchange": await reads.exchange_times(
                    readers_channels(current, readers),
                    agents=agent_endpoints(current),
                    readers=readers,
                ),
                "through": read_through(current, readers),
            }
            # Every answer above came from the current view and the store.
            assert isinstance(await runtime.current(context), CurrentContextState)
            assert runtime.contexts.history_loads(context) == 0

            complete = await runtime.contexts.snapshot(context)
            assert complete.communication.held is None
            assert runtime.contexts.history_loads(context) == 1
            answered = await _answers(host, context, channels, oldest.message_id)
            assert not _differences(held, answered), _differences(held, answered)
            assert (await runtime.contexts.snapshot(child)).communication.held is None
            assert await _receipts(host, child) == held_child

            messages = complete.communication.all_messages()
            lacking = {}
            for item in channels:
                in_channel = [m for m in messages if m.channel_id == item]
                assert len(in_channel) > RECENT_MESSAGES_PER_CHANNEL + 1
                lacking[item] = sum(
                    not current.communication.holds_message(m.message_id)
                    for m in in_channel
                )
            # The view lacks some of the person's Channel, which the queries read.
            assert lacking[channel], lacking
            # The card nobody answered is still listed among the requests.
            (card,) = (
                message
                for message in messages
                if isinstance(message.content, InteractionRequestContent)
            )
            assert str(card.message_id) in str(held["requests"])
            answer = pending_requests_for_reader(
                complete.communication, readers, unanswerable_runs=frozenset()
            )
            assert stored["pending"] == answer
            pending_ids = frozenset(message.message_id for message in answer)
            unanswerable = frozenset(
                (message.content.context_id, message.content.run_id)
                for message in messages
                if isinstance(message.content, InteractionRequestContent)
                and message.content.run_id is not None
                and message.message_id not in pending_ids
            )
            attention = attention_by_channel(
                complete.communication, readers, unanswerable_runs=unanswerable
            )
            assert stored["attention"] == attention
            alerts = unread_alerts_for_reader(complete.communication, readers)
            assert alerts
            assert stored["alerts"] == alerts
            assert stored["delivered"] == delivered_messages_for_reader(
                complete.communication, readers, owner=context
            )
            for item in channels:
                assert stored["counts"][item] == reply_descendant_counts(
                    complete.communication, item
                )
            thread = reply_thread_for_channel(
                complete.communication, channel, oldest.message_id, limit=10
            )
            assert stored["thread"].root == thread.root.message_id
            assert stored["thread"].replies == tuple(
                reply.message_id for reply in thread.replies
            )
            kept = await runtime.contexts.read_receipt_buckets(
                context, complete.log_position
            )
            assert kept is not None
            period = ReceiptPeriodFacts.from_state(complete, kept)
            assert tuple(sorted(stored["exchange"].received)) == period.received
            assert tuple(sorted(stored["exchange"].answered)) == period.answered
            assert stored["through"] == {
                cursor.channel_id: cursor.through_index
                for cursor in complete.communication.channel_read_cursors
                if cursor.reader_endpoint_id in readers
            }

            # Paging newest first by kind and sender equals the complete pages.
            person = next(iter(readers))
            for item, sender, kind in (
                *((item, None, None) for item in channels),
                (channel, person, None),
                (side, context_endpoint_id(child), None),
                (channel, None, MessageContentKind.TEXT),
                (channel, EndpointId("no-such-endpoint"), None),
            ):
                before = None
                while True:
                    page = messages_for_channel(
                        complete.communication,
                        item,
                        limit=7,
                        before_message_id=None
                        if before is None
                        else before.message.message_id,
                        sender_endpoint_id=sender,
                        content_kind=kind,
                    )
                    rows = await reads.channel_page(
                        item,
                        before=None if before is None else before.order,
                        limit=8,
                        sender=sender,
                        kind=kind,
                    )
                    assert tuple(row.message for row in rows[:7]) == page.messages
                    assert (len(rows) > 7) is page.has_more
                    if not page.has_more:
                        break
                    before = rows[6]

            assert await _directory_row_matches(host, context, held_row, complete)

    # An inference on the reopened, bounded Context materializes an
    # attachment that only its history names.
    async with scripted_inference(root, monkeypatch, ("Noted.",)):
        async with open_lane_host(root) as host:
            observed = host_server_state(host.app)
            runtime = observed.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(personal_id)
            current = await runtime.current(context)
            assert isinstance(current, CurrentContextState)
            assert not current.communication.holds_message(sent.message_id)
            assert runtime.contexts.history_loads(context) == 0
            asked = MessageId(
                await post_directed_message(host, personal_id, "Read the report")
            )
            state = await wait_for_context_state(
                observed,
                context_id=personal_id,
                predicate=lambda state: _took(state, asked) and _idle(state),
                what="Personal to read the report and go idle",
            )
            (took,) = (
                admission
                for admission in state.inferences
                if admission.origin.input_message_id == asked
                or asked in admission.additional_input_ids
            )
            assert took.lifecycle is not None
            assert took.lifecycle.phase is InferencePhase.SUCCEEDED
            assert len(_report_copies(root)) == 1


async def _directory_row_matches(
    host: LaneHost, context: ContextId, held_row: dict, complete: ContextState
) -> bool:
    """The row read over the current view states what the complete state does."""

    readers = reader_endpoints(complete)
    pending = pending_requests_for_reader(
        complete.communication, readers, unanswerable_runs=frozenset()
    )
    attention = attention_by_channel(
        complete.communication, readers, unanswerable_runs=frozenset()
    )
    assert held_row["pending_request_count"] == len(pending)
    assert held_row["unread_count"] == sum(
        summary.unread_info_message_count for summary in attention.values()
    )
    first_unread = min(
        (
            summary.first_unread_info_message_id
            for summary in attention.values()
            if summary.first_unread_info_message_id is not None
        ),
        key=lambda identity: complete.communication.message_order(identity),
    )
    assert held_row["first_unread"]["message_id"] == str(first_unread)
    # Loading history leaves the row's answer as it was.
    return await _directory_row(host, context) == held_row
