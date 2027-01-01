"""Personal hands its messages to a message-source subscription.

A real Host runs Personal on the CodeRun path; the model's turns are scripted.
Personal subscribes its own Dashboard channel with an action. Every message
the subscription matches is claimed by it and runs the action as a
subscription CodeRun, so the model is not woken; an action that raises
NeedsDecision hands that one message to the model with its reason.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import Person
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_SUBSCRIBE = """async def file_mail(event):
    if "urgent" in event["text"]:
        raise NeedsDecision("This mail is marked urgent")
    return len(event["text"])

await events.subscribe(
    events.source.messages(channel=me.dashboard.channel_id),
    file_mail,
    name="Mail filing",
)"""

_MAILS = 20


async def _requests_settle(inference: QueuedInferenceServer) -> int:
    assert await anyio.to_thread.run_sync(
        inference.all_scripted_responses_sent.wait,
        RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    await anyio.sleep(1)
    return inference.request_count


@pytest.mark.anyio
async def test_twenty_messages_claimed_by_a_subscription_wake_personal_once_for_the_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        ("The supplier Workspace is ready.",),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer for the supplier contracts",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("supplier-contracts"),
            )
            assert isinstance(created, Success), created
            await _requests_settle(inference)
            inference.enqueue_response(
                execute_python_turn("File my mail as it arrives.", _SUBSCRIBE)
            )
            inference.enqueue_response("Mail filing is on.")
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Please file my mail.")
            subscribed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_run_ends)
                and any(
                    record.status.value == "active" for record in state.subscriptions
                ),
                what="Personal to subscribe its Dashboard channel",
            )
            (registration,) = subscribed.code_run_ends
            assert registration.outcome is CodeRunOutcome.SUCCEEDED, (
                registration.detail,
                registration.traceback,
            )
            requests = await _requests_settle(inference)
            before = len(subscribed.code_run_ends)

            for index in range(_MAILS):
                await post_directed_message(
                    host, context, f"Invoice {index} from the supplier"
                )
            filed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) >= before + _MAILS,
                what="every mail to run the filing action",
            )
            actions = filed.code_run_ends[before:]
            assert [settled.outcome for settled in actions] == [
                CodeRunOutcome.SUCCEEDED
            ] * _MAILS
            await anyio.sleep(1)
            assert inference.request_count == requests
            claimed = [
                item
                for item in filed.inputs
                if item.claimed_by is not None
                and item.claimed_by.kind.value == "subscription"
            ]
            assert len(claimed) == _MAILS

            inference.enqueue_response("I will read the urgent mail myself.")
            await post_directed_message(host, context, "urgent: the server is down")
            decided = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) >= before + _MAILS + 1,
                what="the urgent mail's action to hand it over",
            )
            assert decided.code_run_ends[-1].outcome is CodeRunOutcome.NEEDS_DECISION
            assert await _requests_settle(inference) == requests + 1
            woken = str(inference.received_payloads[-1]["messages"])
            assert "This mail is marked urgent" in woken
            assert "the server is down" in woken
            # The prompt lists the Workspace, and the mail routed past the
            # model since its last turn.
            assert created.unwrap().context_id in woken
            assert str(claimed[-1].source_message_id) in woken


@pytest.mark.anyio
@pytest.mark.parametrize("wait", ["slow", "person"])
async def test_mail_runs_while_an_earlier_action_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    program = """import asyncio
release = asyncio.Event()
async def file_mail(event):
    if event["text"] == "First":
        if WAIT == "person":
            await me.dashboard.request_choice("File it?", body="Choose.", options=[
                {"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}])
        else:
            await me.dashboard.send("Holding the first invoice")
            await release.wait()
    elif event["text"] == "Last":
        release.set()
    return event["text"]

await events.subscribe(events.source.messages(channel=me.dashboard.channel_id), file_mail)
""".replace("WAIT", repr(wait))
    turns = (execute_python_turn("File the invoices.", program), "Ready.")
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await person.write(context, "Start filing")
            ready = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(
                    state.subscriptions and state.code_run_ends
                ),
                what="the filing subscription",
            )
            await _requests_settle(inference)
            await person.write(context, "First")
            if wait == "person":
                (card,) = await person.asked(context)
            else:
                await person.told(context, "Holding the first invoice")
            for text in ("Second", "Third", "Fourth"):
                await person.write(context, text)
            fired = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: state.subscriptions[0].fire_count == 4,
                what="all four messages to fire",
            )
            assert (
                len(fired.code_runs) - len(ready.code_runs) + len(fired.pending_firings)
                == 4
            )
            others = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 4,
                what="three invoices filed while the first waits",
            )
            assert sorted(end.value_excerpt for end in others.code_run_ends[1:]) == [
                repr("Fourth"),
                repr("Second"),
                repr("Third"),
            ]
            if wait == "person":
                await person.answer(
                    context, card, {"intent": "choose_one", "selected_value": "yes"}
                )
            else:
                await person.write(context, "Last")
            ended = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: not state.open_code_runs
                and len(state.code_run_ends) >= 5,
                what="the first invoice to finish",
            )
            assert any(
                end.value_excerpt == repr("First") for end in ended.code_run_ends
            )
