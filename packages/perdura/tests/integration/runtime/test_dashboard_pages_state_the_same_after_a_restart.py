"""Every Dashboard page answers the same after its Host started again.

Personal leaves a card nobody answers, sends a file with an alert, and posts a
log longer than a page, while a child it delegated to posts as long a one on the
Channel they share; the person replies to the oldest log entry. The Channel
lists and history pages, the reply thread, the search, the receipts and the
directory row then state what was stored, and state it again after a restart.
An Inference after that restart is handed the file only an old Message names.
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
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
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

# More than one page of the queries below.
_POSTED = 30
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
    so only the list is read here.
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
async def test_every_page_states_the_same_after_a_restart(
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
                    for message in state.messages
                ),
                what="the child's log to reach Personal",
            )
            (last_side,) = (
                message.message_id
                for message in posted.messages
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
            channels = (channel, side)
            context = ContextId(personal_id)
            stated = await _answers(host, context, channels, oldest.message_id)
            stated_child = await _receipts(host, child)
            stated_row = await _directory_row(host, context)

    # The card nobody answered is listed, and every entry of the log is paged.
    assert stated["requests"]["messages"]
    assert stated_row["pending_request_count"] == 1
    shown = str(stated["pages"])
    assert all(f"log entry {index}" in shown for index in range(_POSTED))
    assert [item["message_id"] for item in stated["thread"]["replies"]] == [str(reply)]
    # The work of the child is in its receipt and in the sums of the Instance.
    assert stated_child["items"][0]["summary"]["code_run_count"] >= 1
    assert stated["period"]["code_run_count"] >= 2
    (report,) = _report_copies(root)
    report.unlink()

    async with scripted_inference(root, monkeypatch, ("Noted.",)):
        async with open_lane_host(root) as host:
            answered = await _answers(host, context, channels, oldest.message_id)
            assert answered == stated
            assert await _receipts(host, child) == stated_child
            row = await _directory_row(host, context)
            assert _unclocked(row) == _unclocked(stated_row)

            asked = MessageId(
                await post_directed_message(host, personal_id, "Read the report")
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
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
