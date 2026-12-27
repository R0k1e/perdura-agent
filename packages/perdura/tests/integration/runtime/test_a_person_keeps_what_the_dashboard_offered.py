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

import pytest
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
from perdura.primitive.identities import ContextId
from pydantic import JsonValue

pytestmark = pytest.mark.anyio

_PACKED_IN = {
    "asked": "released_dashboard_1",
    "handed": "released_handed_work_1",
    "granted": "released_granted_work_1",
    "long": "released_long_conversations_1",
}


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
        ".retention_max_traces",
        "It is retention_max_diagnostics.",
    ),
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


class _Agreeing(QueuedInferenceServer):
    """Says one word to whatever is asked."""

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        return super()._answer_outside_the_script(request) or "Noted."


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
    with _Agreeing([]) as inference:
        await write_scripted_models(packed.root, inference.port, (ScriptedModel(),))
        async with packed.opened() as host:
            now: dict[str, JsonValue] = {}
            for path in before:
                answer = await host.http.get(f"/ui-api/v1/{path}")
                now[path] = answer.json()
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
    with _Agreeing([]) as inference:
        await write_scripted_models(packed.root, inference.port, (ScriptedModel(),))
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
