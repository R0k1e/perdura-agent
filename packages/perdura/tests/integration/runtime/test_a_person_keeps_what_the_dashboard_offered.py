"""What the Dashboard of a release offered a person, it offers after the upgrade.

The answers are those v0.1.4 gave for five Instances after a plain restart. The
new Host is asked for the same paths. Every entry and value the old answers hold
is there again, under its name or the one it has now, or a reason stands below.
Nothing here says which cards, files or marks there must be.
"""

from __future__ import annotations

import json
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.lived_instance import LivedInstance, PackedInstance
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    write_scripted_models,
)
from helpers.released_dashboard import dashboard_answers, lost_offers
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.events import SubscriptionId
from perdura.primitive.identities import ContextId
from pydantic import JsonValue

pytestmark = pytest.mark.anyio

_PACKED_IN = {
    "asked": "released_dashboard_1",
    "handed": "released_handed_work_1",
    "granted": "released_granted_work_1",
    "long": "released_long_conversations_1",
}

# Update the model the saved Contexts already use. Adding a new default leaves
# their original model pointing at the port used when the store was recorded.
_RELEASED_MODEL = ScriptedModel(model_id="default")


# Where something of the release is no more, a text it holds, and why.
_REASONS = (
    # Runs and Steps are Inferences and CodeRuns now, and a Context has no goal
    # that settles: it works on, and each WorkItem says how it ended.
    ("*.goal", "", "The first message of the conversation says it."),
    ("*.goal_status", "", "No goal settles."),
    ("*.outcome_at", "", "No goal settles."),
    ("*/result.*", "", "What it returned is a message to who asked."),
    ("*.items.*step_id", "", "The end of an Inference names the Inference."),
    ("*.items.step_seq", "", "The end of an Inference names the Inference."),
    ("*.work_items.steps", "", "Each CodeRun names the WorkItems it served."),
    ("*/receipts.items.latest_run", "", "Each CodeRun names its WorkItems."),
    ("*/receipts.items.wait", "", "The outcome says that it waits."),
    ("*/progress.work_items.wait", "", "Its receipt says that it waits."),
    ("*.messages.run_inbox_deliveries", "", "No Run holds an inbox."),
    ("*.messages.meta.origin.kind", "", "Only code sends, so it names no kind."),
    ("*.messages.meta.origin.operation_id", "", "It names the CodeRun."),
    ("*.items.terminal.kind", "", "It is the status of the CodeRun."),
    ("*.items.terminal.error.*", "", "The summary of the error says it."),
    ("*/activity.items", '"work.wait.', "A wait is a state, not a fact."),
    ("*.home.work.activity", '"work.wait.', "A wait is a state, not a fact."),
    # A Run that waited had ended its turn.
    ("*.waits_only_for_reply", "", "The open requests are counted beside it."),
    ("*/progress.runs", '"phase": "waiting"', "A turn that ended before the last."),
    ("*/channels.has_active_run", "", "Timers due since woke v0.1.4 at its start."),
    ("*.home.working", "", "Timers due since woke v0.1.4 at its start."),
    # The upgraded Host did the work again that had failed, and it succeeded.
    ("*.failed_run_count", "", "The failed work was done again."),
    ("*.attention_run_id", "", "The failed work was done again."),
    ("attention.failed_runs", "", "The failed work was done again."),
    ("*.latest_run.*", "", "The failed work was done again."),
    # An Event runs a function, whose code the page shows.
    ("*/events.action", "Resident content", "The Host's own watch wakes nobody."),
    ("*/events.action.*", "", "The page shows the code of the function."),
    ("*/events.last_run", "", "The page of its firings says it."),
    ("*/events/activity.execution.*", "", "The error says how the command ended."),
    ("*/activity.items.spawn", "", "The page of its firings says it."),
    # What the release made while it answered, or could not reach.
    ("*/files/tree.nodes", "reference-inputs", "Made by the start of v0.1.4."),
    ("*/files/tree.*", "", "A folder made by the start of v0.1.4."),
    ("plugins/im/connections.*", "", "Only the recording had no network."),
    # Parts of the release that have another name or are gone.
    ("*.rules", ":file-refusal:", "No rule may open these paths any more."),
    ("plugins/catalog.*", "message_guide", "No Plugin brings a guide of this kind."),
    (
        "settings/instance.*",
        ".code_context_keep_steps",
        "The observation window says how many steps stay.",
    ),
    ("*.latest_unread_excerpt", "", "Shown where the work last moved."),
    ("*.unread_message_count", "", "Shown where the work last moved."),
)


def _cards(answers: dict[str, JsonValue]) -> dict[str, str]:
    """How each card stands for the person: open, or how it ended."""

    return {
        row["message_id"]: row["data"]["lifecycle"]["state"]
        for path, page in answers.items()
        if "/messages" in path
        for row in json.loads(json.dumps(page))["messages"]
        if row["data"].get("lifecycle")
    }


def _unexplained(lost: list[tuple[str, JsonValue]]) -> list[str]:
    said = [(where, json.dumps(value)) for where, value in lost]
    return sorted(
        {
            f"{where}: {value[:300]}"
            for where, value in said
            if not any(
                fnmatchcase(where, place) and text in value
                for place, text, _reason in _REASONS
            )
        }
    )


async def _check_watches(
    host: LaneHost, before: dict[str, JsonValue], now: dict[str, JsonValue]
) -> None:
    """The Events page still shows each Host watch. Only Agent rules wake it."""

    for path, page in before.items():
        if not path.partition("?")[0].endswith(
            ("/progress", "/receipts")
        ) or not isinstance(page, dict):
            continue
        context = path.rsplit("/", 1)[0]
        events = context + "/events"
        view = await host.on_loop(
            view_context,
            host_server_state(host.app).services.runtime,
            context.removeprefix("contexts/"),
        )
        original = {
            item["event_id"]: item for item in json.loads(json.dumps(before[events]))
        }
        current = {
            item["event_id"]: item for item in json.loads(json.dumps(now[events]))
        }
        shown = json.loads(json.dumps(now[path]))["continuation_conditions"]
        conditions = page["continuation_conditions"]
        assert isinstance(conditions, list)
        agent: list[JsonValue] = []
        for condition in conditions:
            assert isinstance(condition, dict)
            identity = condition["event_id"]
            assert isinstance(identity, str)
            if original[identity]["origin"] != "runtime":
                agent.append(condition)
                continue
            record = view.subscription(SubscriptionId(identity))
            assert record.registered_message_id == condition["source_message_id"]
            watch = current[identity]
            assert watch["origin"] == "runtime"
            assert watch["owner_context_id"] == original[identity]["owner_context_id"]
            assert watch["registered_at"] == original[identity]["registered_at"]
            assert watch["status"] == original[identity]["status"] == "active"
            assert watch["source"] == condition["source"]
            assert watch["next_fire_at"] == condition["next_fire_at"]
            assert all(item["event_id"] != identity for item in shown)
        page["continuation_conditions"] = agent


class _Agreeing(QueuedInferenceServer):
    """Says one word to whatever is asked."""

    def __init__(self) -> None:
        super().__init__([])
        self.reading = Event()
        self.reading.set()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if "Read the workspace again." in json.dumps(request.payload):
            assert self.reading.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return super()._answer_outside_the_script(request) or "Noted."


async def _read_reclaimed(
    host: LaneHost,
    inference: _Agreeing,
    before: dict[str, JsonValue],
    now: dict[str, JsonValue],
) -> None:
    """Check the same memory and settings while the reclaimed child is open again."""

    for path, page in before.items():
        if (
            not path.endswith("/memory")
            or not isinstance(page, dict)
            or not page["available"]
        ):
            continue
        memory = now[path]
        assert isinstance(memory, dict)
        base = path.removesuffix("/memory")
        settings = f"{base}/settings"
        old_settings, new_settings = before[settings], now[settings]
        assert isinstance(old_settings, dict) and isinstance(new_settings, dict)
        if memory["available"] and (
            old_settings["read_only"] or not new_settings["read_only"]
        ):
            continue
        context = base.removeprefix("contexts/")
        detail = (await host.http.get(f"/ui-api/v1/{base}")).json()
        assert detail["reopens_on_message"]
        assert detail["lifecycle"] in {"closing", "closed"}
        if not memory["available"]:
            assert memory["memory_root"] is None
        inference.reading.clear()
        try:
            await post_directed_message(host, context, "Read the workspace again.")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: view.record.lifecycle is ContextLifecycle.OPEN,
                what="the reclaimed child to reopen",
            )
            for key in (path, settings):
                now[key] = (await host.http.get(f"/ui-api/v1/{key}")).json()
        finally:
            inference.reading.set()


@pytest.mark.parametrize("name", ["lived", *_PACKED_IN])
async def test_every_offer_of_the_released_dashboard_is_there(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed: PackedInstance = (
        LivedInstance(tmp_path, monkeypatch)
        if name == "lived"
        else PackedInstance(_PACKED_IN[name], tmp_path, monkeypatch)
    )
    before = dashboard_answers(name)
    stopped_at = float(packed.last_fact())
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    model = ScriptedModel() if name == "lived" else _RELEASED_MODEL
    with _Agreeing() as inference:
        await write_scripted_models(packed.root, inference.port, (model,))
        async with packed.opened() as host:
            now: dict[str, JsonValue] = {}
            for path in before:
                answer = await host.http.get(f"/ui-api/v1/{path}")
                now[path] = answer.json()
            await _read_reclaimed(host, inference, before, now)
            await _check_watches(host, before, now)
    lost = lost_offers(before, now, stopped_at=stopped_at)
    assert _unexplained(lost) == []
    assert _cards(now) == _cards(before)


async def _answered(
    host: LaneHost, context: ContextId, card: dict[str, JsonValue], *, again: bool
) -> tuple[int, str]:
    """Answer a card as the Dashboard does: with the first thing it offers."""

    intent = card["intent"]
    fields = card.get("fields") or [{}]
    options = card.get("options") or [{}]
    assert isinstance(fields, list) and isinstance(options, list)
    field, option = fields[0], options[0]
    assert isinstance(field, dict) and isinstance(option, dict)
    reply: dict[str, JsonValue] = {
        "channel_id": card["channel_id"],
        "reply_to_message_id": card["message_id"],
    }
    way = "respond"
    if intent == "collect_secret":
        way = "respond-secret"
        reply["answers"] = [{"field_key": field["key"], "value": "made-up"}]
        reply["scope"] = "context"
    else:
        said: dict[str, JsonValue] = {
            "approval": {"decision": "deny" if again else "approve"},
            "confirmation": {"confirmed": not again},
            "collect_input": {
                "answers": [{"field_key": field.get("key"), "value": f"{again}"}]
            },
            "choose_one": {"selected_value": option.get("value")},
            "choose_many": {"selected_values": [option.get("value")]},
        }[str(intent)]
        reply["response"] = {"intent": intent, **said}
    key = f"{card['message_id']}-{again}"[-60:]
    answer = await host.http.post(
        f"/ui-api/v1/contexts/{context}/channels/messages/{way}",
        json=reply,
        headers=headers(key, key),
    )
    return answer.status_code, answer.text


async def test_every_open_card_is_answered_once_and_wakes_its_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = PackedInstance(_PACKED_IN["asked"], tmp_path, monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    kinds: set[str] = set()
    with _Agreeing() as inference:
        await write_scripted_models(packed.root, inference.port, (_RELEASED_MODEL,))
        async with packed.opened() as host:
            server = host_server_state(host.app)
            attention = (await host.http.get("/ui-api/v1/attention")).json()
            for asked in attention["pending_requests"]:
                context = ContextId(asked["context_id"])
                path = (
                    f"/ui-api/v1/contexts/{context}/channels/{asked['channel_id']}"
                    "/messages"
                )
                await wait_for_context_state(
                    server, context_id=context, predicate=parked, what="the Agent"
                )
                rows = (await host.http.get(path)).json()["messages"]
                (request,) = (
                    row["data"]["request"]
                    for row in rows
                    if row["message_id"] == asked["message_id"]
                )
                kinds.add(request["intent"])
                card = {**request, **asked}
                before = inference.request_count
                status, text = await _answered(host, context, card, again=False)
                assert status == 200, text
                await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda view, before=before: (
                        inference.request_count > before and parked(view)
                    ),
                    what=f"the Agent to read the answer to {asked['title']}",
                )
                heard = json.dumps(inference.received_payloads[before:])
                assert f"replying to {asked['message_id']}" in heard
                count = inference.request_count
                status, text = await _answered(host, context, card, again=True)
                assert status == 409, text
                assert inference.request_count == count
                (state,) = (
                    row["data"]["lifecycle"]["state"]
                    for row in (await host.http.get(path)).json()["messages"]
                    if row["message_id"] == asked["message_id"]
                )
                assert state == "answered"
            left = (await host.http.get("/ui-api/v1/attention")).json()
    assert left["pending_requests"] == []
    assert len(attention["pending_requests"]) == 9
    assert len(kinds) == 6, kinds
