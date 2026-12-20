"""Code speaks, reads and asks a person on the Channels of its own Context."""

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import NetworkNamespace, PermissionLevel
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SPEAK_AND_READ = """\
from datetime import datetime
from zoneinfo import ZoneInfo

report = me.workspace / "report.md"
report.write_text("# Harvest\\n")
sent = await me.dashboard.send("The report is ready", files=["report.md"], alert=True)
await me.dashboard.send("One more note", reply_to=sent)
page = await me.dashboard.messages(limit=2)
thread = await me.dashboard.thread(reply_to=sent)
(
    [row["data"]["text"] for row in page["messages"]],
    page["has_more"],
    [item["name"] for item in thread["root"]["attachments"]],
    [row["data"]["text"] for row in thread["replies"]],
    me.instructions == me.get(me.context_id).instructions,
    me.endpoint_id,
    datetime.fromisoformat(me.started_at).timestamp(),
)
"""


async def test_code_sends_a_file_and_reads_its_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Send the report.", _SPEAK_AND_READ), "The report was sent."),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Send me the report")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the code to send its report",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt is not None
            *read, started_at = literal_eval(run.value_excerpt)
            assert read == [
                ["One more note", "The report is ready"],
                True,
                ["report.md"],
                ["One more note"],
                True,
                str(context_endpoint_id(ContextId(context))),
            ]
            (asked,) = (
                message.occurred_at
                for message in settled.communication.messages
                if getattr(message.content, "text", None) == "Send me the report"
            )
            assert started_at >= int(asked)
            sent = next(
                message
                for message in settled.communication.messages
                if getattr(message.content, "text", None) == "The report is ready"
            )
            assert sent.alert
            (attached,) = sent.attachments
            channel = operator_channel_id(ContextId(context))
            listed = await host.http.get(
                f"/ui-api/v1/contexts/{context}/channels/{channel}/messages"
            )
            (shown,) = (
                row
                for row in listed.json()["messages"]
                if row["message_id"] == str(sent.message_id)
            )
            assert [item["resource_id"] for item in shown["attachments"]] == [
                str(attached.resource_id)
            ]


def _awaits_an_answer(state: ContextState) -> bool:
    return any(
        operation.request.name == InteractionOperation.GET.value
        for operation in state.unsettled_operations()
    )


def _approvals(state: ContextState) -> tuple[str, ...]:
    return tuple(
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and requirement.",
)
def _ask_then_fetch(url: str) -> str:
    """Fetch twice after asking for the endpoint the network switch closed."""

    requirement = network_endpoint_requirement(
        http_destination(url),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    ).model_dump(mode="json")
    return (
        "async def fetch():\n"
        "    try:\n"
        f"        await web.download({url!r})\n"
        "    except Exception as failure:\n"
        "        return 'denied' if 'denied' in str(failure) else repr(failure)\n"
        "    return 'fetched'\n"
        f"asked = [{{'requirements': [{requirement!r}], 'reason': 'Fetch the sheet'}}]\n"
        "first = await me.dashboard.request_approval(asked)\n"
        "again = None\n"
        "if first['decision'] == 'deny':\n"
        "    try:\n"
        "        await me.dashboard.request_approval(asked)\n"
        "    except Exception as failure:\n"
        "        again = 'refused' if 'denied' in str(failure) else repr(failure)\n"
        "(first['decision'], again, await fetch(), await fetch())"
    )


async def _answer(host: LaneHost, context: str, card: str, decision: str) -> None:
    answered = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context))),
            "reply_to_message_id": card,
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card}", f"answer-{card}"),
    )
    assert answered.status_code == 200, answered.text


@pytest.mark.parametrize(
    ("decision", "read", "cards"),
    [
        ("approve", ("approve", None, "fetched", "denied"), 2),
        ("for_task", ("for_task", None, "fetched", "fetched"), 1),
        ("deny", ("deny", "refused", "denied", "denied"), 2),
    ],
    ids=["once", "workspace", "denied"],
)
async def test_code_asks_for_a_permission_and_uses_the_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
    read: tuple[str | None, ...],
    cards: int,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Ask to fetch the sheet.",
                    _ask_then_fetch(origin.url("/hello")),
                    background=True,
                ),
                "I asked for the sheet.",
                "The sheet is settled.",
            ),
        ):
            async with open_lane_host(tmp_path) as host:
                closed = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False}},
                    headers={"Idempotency-Key": "close-the-network"},
                )
                assert closed.status_code == 200, closed.text
                context = await personal_context_id(host)
                server = host_server_state(host.app)
                await post_directed_message(host, context, "Fetch the sheet")
                asked = await wait_for_context_state(
                    server,
                    context_id=context,
                    # An answer that comes before the code waits for it would
                    # start an inference of its own.
                    predicate=lambda state: (
                        bool(_approvals(state)) and _awaits_an_answer(state)
                    )
                    or bool(state.code_runs.settled),
                    what="the code to wait for the approval",
                )
                assert not asked.code_runs.settled, [
                    run.traceback or run.value_excerpt
                    for run in asked.code_runs.settled
                ]
                (card,) = _approvals(asked)
                await _answer(host, context, card, decision)
                # A later download asks for itself until a denial covers it.
                answered = [card]
                while True:
                    settled = await wait_for_context_state(
                        server,
                        context_id=context,
                        predicate=lambda state: bool(state.code_runs.settled)
                        or len(_approvals(state)) > len(answered),
                        what="the code to end or to ask again",
                    )
                    if settled.code_runs.settled:
                        break
                    answered.append(_approvals(settled)[-1])
                    await _answer(host, context, answered[-1], "deny")
                (run,) = settled.code_runs.settled
                assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
                assert run.value_excerpt is not None
                assert literal_eval(run.value_excerpt) == read
                assert len(_approvals(settled)) == cards
