"""The Agent edits its own context; Maintenance rewrites it as a whole.

Each test drives a native Host with a scripted provider and reads what the
provider was sent: the system message, the stable first user message (the
Context's role, standing context and work history, whose ends are the cache
breakpoints), the sealed tail blocks and volatile state and input.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    UnmeasuredInferenceServer,
    code_tool_turn,
    scripted_inference,
    write_scripted_models,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOrigin,
    CodeRunOutcome,
    InferencePhase,
)
from perdura.kernel.context.context_sections import ENTRY_SOURCE_LIMIT, ContextEntry
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

_STANDING = "\n\n[Standing context]"
_HISTORY = "\n\n[Work history]"


def _messages(payload: object) -> list[str]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return [str(message["content"]) for message in messages]


def breakpoints(payload: object) -> tuple[str, str, str]:
    """The three cached prefixes of one request: through T1, T2 and T3."""

    system, stable, *_ = _messages(payload)
    routing = stable.index(_STANDING)
    standing = stable.index(_HISTORY)
    return (
        system + stable[:routing],
        system + stable[:standing],
        system + stable,
    )


def _volatile(payload: object) -> str:
    return "\n\n".join(_messages(payload)[2:])


def _maintenance_ended(state: ContextView) -> bool:
    return any(
        item.maintenance
        and item.lifecycle is not None
        and item.lifecycle.phase is not InferencePhase.QUEUED
        for item in state.inferences
    )


@pytest.mark.anyio
async def test_a_tail_settlement_names_only_the_entries_this_edit_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "Recorded.",
            code_tool_turn(
                "Condense the first three entries.",
                "first, second, third = me.context.tail[:3]\n"
                "print(first['id'], second['id'], third['id'])\n"
                "del me.context.tail[:2]\n"
                "third['text'] = 'Revised figure'\n"
                "me.context.tail.append({'text': 'Check the total'})\n"
                "await me.maintain('publish')",
            ),
            "Ready.",
            "Published.",
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Initial figures")
            await converse(host, context, "Condense them")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: view.sections.head.published_version > 0,
                what="the edit to publish",
            )
            (edit,) = state.code_run_ends
            assert edit.outcome is CodeRunOutcome.SUCCEEDED, edit.traceback
            first, second, third = edit.stdout_tail.split()
            (added,) = [
                entry.id
                for entry in state.sections.tail
                if entry.text == "Check the total"
            ]
            await converse(host, context, "Show the result")
            lines = _volatile(inference.received_payloads[-1]).splitlines()
            changes = [
                re.findall(r"e_\w+", line)
                for line in lines
                if line in edit.context_notes and "e_" in line
            ]
            assert changes == [[first, second], [third], [added]], edit.context_notes
            assert all("Revised figure" not in note for note in edit.context_notes)


@pytest.mark.anyio
async def test_a_tail_edit_waits_for_publication_and_state_changes_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Load the export.",
                "export_rows = 'Raw export: ' + 'row;' * 200\nlen(export_rows)",
            ),
            "Loaded.",
            code_tool_turn(
                "Fold the export and hide the variable.",
                "me.context.tail[:] = [\n"
                "    dict(entry, text='Export loaded: 200 rows.')\n"
                "    if 'Raw export' in entry['text'] else entry\n"
                "    for entry in me.context.tail\n"
                "]\n"
                "me.context.state[:] = [\n"
                "    entry for entry in me.context.state if entry['id'] != 'var:export_rows'\n"
                "]\n"
                "me.context.standing.append({'kind': 'fact', 'text': 'Exports are CSV.'})\n"
                "len(me.context.tail)",
            ),
            "Folded.",
            "Still here.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Load the export")
            await converse(host, context, "Tidy what you just loaded")
            await converse(host, context, "Anything left?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_run_ends) == 2,
                what="both CodeRuns to settle",
            )
            folding = state.code_run_ends[-1]
            assert folding.outcome is CodeRunOutcome.SUCCEEDED, folding.traceback
            assert any(
                "Standing context and work history change only in Maintenance" in note
                for note in folding.context_notes
            )
            payloads = [
                payload
                for payload in inference.received_payloads
                if len(_messages(payload)) >= 3
            ]
            before, after = payloads[2], payloads[-1]
            assert "Raw export" in _volatile(before)
            assert "[var:export_rows]" in _volatile(before)
            assert "Raw export" in _volatile(after)
            assert any("Raw export" in entry.text for entry in state.sections.tail)
            assert any("Maintenance" in note for note in folding.context_notes)
            assert "var:export_rows withdrawn" in _volatile(after), (
                folding.context_notes
            )
            assert "Exports are CSV." not in _messages(after)[1]
            # The edit changed only what follows the breakpoints.
            assert breakpoints(after) == breakpoints(before)
            assert len({breakpoints(payload) for payload in payloads}) == 1


@pytest.mark.anyio
async def test_a_hidden_state_entry_returns_when_its_value_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Set the counter.", "counter = 1\ncounter"),
            "Set.",
            code_tool_turn(
                "Hide the counter.",
                "me.context.state[:] = [\n"
                "    entry for entry in me.context.state if entry['id'] != 'var:counter'\n"
                "]\nNone",
            ),
            "Hidden.",
            code_tool_turn("Bump the counter.", "counter = 2\ncounter"),
            "Bumped.",
            "Shown again.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Set a counter")
            await converse(host, context, "Hide it")
            hidden = len(inference.received_payloads)
            await converse(host, context, "Bump it")
            await converse(host, context, "Show me")
            payloads = inference.received_payloads
            assert "var:counter withdrawn" in _volatile(payloads[hidden])
            assert "[var:counter]" in _volatile(payloads[-1])


@pytest.mark.anyio
async def test_variables_share_one_bound_in_the_current_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Make many variables.",
                "for index in range(60):\n"
                "    globals()[f'v{index:02d}'] = 'x' * 300\n"
                "None",
            ),
            "Made.",
            "Still here.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Make many variables")
            await converse(host, context, "What is left?")
            prompt = _volatile(inference.received_payloads[-1])
            state = prompt.rpartition("[Current state]")[2]
            assert "[var:v00]" in state
            assert "[var:v59]" not in state
            assert "variables omitted" in state
            assert len(state) < 10_000


@pytest.mark.anyio
async def test_required_state_cannot_be_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Track the invoice review.",
                "item = await work.create('Review invoices', done_when='All checked')\n"
                "item.work_item_id",
            ),
            "Tracked.",
            # The Runtime reminds the Agent of the open item each time it goes
            # idle before the next message arrives.
            *(["Still tracked."] * 5),
        ),
    ) as inference:
        inference.answer_when(
            "Clear your state",
            code_tool_turn("Hide every state entry.", "me.context.state.clear()\nNone"),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Track the invoice review")
            await converse(host, context, "Clear your state")
            await converse(host, context, "What are you doing?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_run_ends) == 2,
                what="both CodeRuns to settle",
            )
            notes = state.code_run_ends[-1].context_notes
            assert any(note.startswith("Restored work:") for note in notes), notes
            assert "Review invoices" in _volatile(inference.received_payloads[-1])


@pytest.mark.anyio
async def test_maintenance_publishes_its_revision_and_keeps_messages_sent_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = "Also: pay the invoices by card"
    asked = "Please tidy your notes"
    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "The invoices are due Friday")
            inference.load(
                (
                    code_tool_turn(
                        "Curate the context.",
                        "assert me.context.maintenance\n"
                        "me.context.standing.append(\n"
                        "    {'kind': 'fact', 'text': 'Invoices are due Friday.'}\n"
                        ")\n"
                        "me.context.history[:] = [\n"
                        "    {'kind': 'history', 'text': 'The user set the invoice due date.'}\n"
                        "]\n"
                        "me.context.tail[:] = []\n"
                        "None",
                    ),
                    "Maintained.",
                    "Card payment noted.",
                )
            )
            inference.hold_first_response()
            # The request for Maintenance is answered by what it asks, so the
            # held first scripted turn is Maintenance's own first request.
            inference.answer_when(
                asked,
                code_tool_turn(
                    "Ask for Maintenance.", "await me.maintain('new facts')"
                ),
            ).answer_when(asked, "Maintenance requested.")
            try:
                await converse(host, context, asked)
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 30.0
                )
                late_id = await post_directed_message(host, context, late)
            finally:
                inference.release_first_response()
            server = host_server_state(host.app)
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: _maintenance_ended(snapshot)
                and answered(snapshot, late_id),
                what="Maintenance and the message sent during it",
            )
            sections = settled.sections
            assert sections.head.maintenance is None
            assert sections.head.published_version > 0
            assert [entry.text for entry in sections.standing] == [
                "Invoices are due Friday."
            ]
            assert [entry.text for entry in sections.history] == [
                "The user set the invoice due date."
            ]
            assert any(late in entry.text for entry in sections.tail)
            assert not any("due Friday" in entry.text for entry in sections.tail)
            assert any(
                "This inference is Maintenance" in _volatile(payload)
                for payload in inference.received_payloads
            )
            answer_payload = inference.received_payloads[-1]
            assert late in _volatile(answer_payload)

        inference.load(("They are due Friday.",))
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "When are the invoices due?")
            (payload,) = inference.received_payloads
            stable = _messages(payload)[1]
            assert "Invoices are due Friday." in stable
            assert "The user set the invoice due date." in stable
            assert late in _volatile(payload)
            assert "The invoices are due Friday" not in _volatile(payload)


@pytest.mark.anyio
async def test_failed_maintenance_keeps_the_previous_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Ask for Maintenance.", "await me.maintain('tidy up')"),
            "Requested.",
            code_tool_turn(
                "Curate the context.",
                "me.context.standing.append({'kind': 'fact', 'text': 'Half done.'})\n"
                "me.context.tail[:] = []\nNone",
            ),
            ProviderRefusal(
                status=400,
                body={"error": {"message": "refused", "type": "invalid_request_error"}},
            ),
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Tidy up when you can")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_maintenance_ended,
                what="the failed Maintenance to end",
            )
            sections = state.sections
            assert sections.head.maintenance is None
            assert sections.standing == ()
            assert any("Tidy up when you can" in entry.text for entry in sections.tail)
            assert [request.reason for request in sections.head.requests] == ["tidy up"]


@pytest.mark.anyio
async def test_an_entry_over_a_limit_is_refused_and_the_other_edits_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One source more than an entry holds.
    assert ENTRY_SOURCE_LIMIT == 64
    curate = (
        "me.context.standing.append({'kind': 'fact', 'text': 'Kept fact.'})\n"
        "me.context.history.append({\n"
        "    'kind': 'history',\n"
        "    'text': 'Cites too much.',\n"
        "    'sources': [f'e_{index}' for index in range(65)],\n"
        "})\n"
        "None"
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Ask for Maintenance.", "await me.maintain('tidy up')"),
            "Requested.",
            code_tool_turn("Curate the context.", curate),
            "Maintained.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Tidy up when you can")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_maintenance_ended,
                what="the Maintenance to end",
            )
            maintained = {
                record.code_run_id
                for record in state.code_runs
                if record.origin is CodeRunOrigin.MAINTENANCE
            }
            (curated,) = (
                item
                for item in state.code_run_ends
                if item.claim.code_run_id in maintained
            )
            assert curated.outcome is CodeRunOutcome.SUCCEEDED
            assert curated.context_notes
            sections = state.sections
            assert [entry.text for entry in sections.standing] == ["Kept fact."]
            assert sections.history == ()


@pytest.mark.anyio
async def test_an_entry_names_the_records_it_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read the original message.",
                "first = next(\n"
                "    e for e in me.context.tail\n"
                "    if e['kind'] == 'message' and 'Quote me' in e['text']\n"
                ")\n"
                "page = await me.history(refs=first['sources'])\n"
                "page['items'][0]['message']['content']['text']",
            ),
            "Read.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Quote me exactly")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_run_ends),
                what="the CodeRun to settle",
            )
            (settled,) = state.code_run_ends
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            assert settled.value_excerpt == repr("Quote me exactly")


def prefix_rows(payloads: list[object], labels: list[str]) -> list[dict[str, object]]:
    """Per first request of each turn: the stable lengths and which cached
    prefixes are byte-identical to the previous turn's."""

    rows: list[dict[str, object]] = []
    previous: tuple[str, str, str] | None = None
    previous_text = ""
    for label, payload in zip(labels, payloads, strict=True):
        current = breakpoints(payload)
        text = "".join(_messages(payload))
        common = next(
            (
                index
                for index, (left, right) in enumerate(
                    zip(previous_text, text, strict=False)
                )
                if left != right
            ),
            min(len(previous_text), len(text)),
        )
        previous_text = text
        rows.append(
            {
                "turn": label,
                "common_prefix_chars": common,
                "t1_chars": len(current[0]),
                "t2_chars": len(current[1]),
                "t3_chars": len(current[2]),
                "request_chars": sum(len(text) for text in _messages(payload)),
                "t1_same": previous is not None and previous[0] == current[0],
                "t2_same": previous is not None and previous[1] == current[1],
                "t3_same": previous is not None and previous[2] == current[2],
            }
        )
        previous = current
    return rows


@pytest.mark.anyio
async def test_cached_prefixes_change_only_when_maintenance_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache measurement: a fixed conversation with a tail prune, a state
    edit and a Maintenance publish. Set PERDURA_CACHE_PREFIX_REPORT to a path
    to keep the per-turn rows as JSON."""

    turns = [
        ("plain", "Hello", ("Hello there.",)),
        (
            "code",
            "Load the export",
            (
                code_tool_turn("Load.", "rows = list(range(500))\nlen(rows)"),
                "Loaded.",
            ),
        ),
        (
            "tail prune",
            "Fold the export",
            (
                code_tool_turn(
                    "Fold.",
                    "me.context.tail[:] = [e for e in me.context.tail"
                    " if 'range(500)' not in e['text']]\nNone",
                ),
                "Folded.",
            ),
        ),
        (
            "state edit",
            "Hide the rows",
            (
                code_tool_turn(
                    "Hide.",
                    "me.context.state[:] = [e for e in me.context.state"
                    " if e['id'] != 'var:rows']\nNone",
                ),
                "Hidden.",
            ),
        ),
        (
            "maintenance request",
            "Tidy up",
            (
                code_tool_turn("Ask.", "await me.maintain('tidy')"),
                "Asked.",
                code_tool_turn(
                    "Curate.",
                    "me.context.standing.append({'kind': 'fact', 'text': 'Rows: 500.'})\n"
                    "me.context.history[:] = [{'kind': 'history', 'text': 'Loaded rows.'}]\n"
                    "me.context.tail[:] = []\nNone",
                ),
                "Maintained.",
            ),
        ),
        ("after publish", "How many rows?", ("500.",)),
        ("next", "Thanks", ("Welcome.",)),
    ]
    script = tuple(turn for _, _, answers in turns for turn in answers)
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            firsts: list[object] = []
            labels: list[str] = []
            for label, text, _ in turns:
                start = len(inference.received_payloads)
                await converse(host, context, text)
                firsts.append(inference.received_payloads[start])
                labels.append(label)
                if label == "maintenance request":
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context,
                        predicate=lambda snapshot: (
                            snapshot.sections.head.published_version > 0
                        ),
                        what="Maintenance to publish",
                    )
    rows = prefix_rows(firsts, labels)
    report = os.environ.get("PERDURA_CACHE_PREFIX_REPORT")
    if report:
        Path(report).write_text(json.dumps(rows, indent=2))
    by_turn = {str(row["turn"]): row for row in rows}
    assert all(row["t1_same"] for row in rows[1:])
    for label in ("code", "tail prune", "state edit", "maintenance request"):
        assert by_turn[label]["t2_same"] and by_turn[label]["t3_same"], by_turn[label]
    assert not by_turn["after publish"]["t2_same"]
    assert not by_turn["after publish"]["t3_same"]
    assert by_turn["next"]["t2_same"] and by_turn["next"]["t3_same"]


# Tokens that hold the protocol and the tool catalog, and little of a tail.
_SMALL_WINDOW = 12_000


@pytest.mark.anyio
async def test_an_over_budget_context_completes_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    pasted = "Pasted log line.\n" * 2600
    with UnmeasuredInferenceServer(
        (
            "Noted.",
            "Ready.",
            code_tool_turn(
                "Fold the pasted log.",
                "assert me.context.maintenance\n"
                "me.context.history[:] = [{'kind': 'history', 'text': 'The user pasted a log.'}]\n"
                "me.context.tail[:] = []\nNone",
            ),
            "Maintained.",
            "Answered.",
        )
    ) as inference:
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(context_window=14_000, max_tokens=1024),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, pasted)
            first = _volatile(inference.received_payloads[0])
            assert _MAINTENANCE not in first
            assert "Pasted log line." in first and pasted not in first
            assert "characters omitted; next: await me.history(refs=[" in first
            await converse(host, context, "Ready?")
            await converse(host, context, "Short question " + "q" * 26000)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: snapshot.active_inference is None
                and not snapshot.sections.head.requests
                and (
                    any(note.text == "Answered." for note in snapshot.notes)
                    or any(
                        item.lifecycle and item.lifecycle.phase is InferencePhase.FAILED
                        for item in snapshot.inferences
                    )
                ),
                what="the answer after publication",
            )
            assert state.sections.head.published_version > 0, (
                inference.refused_turn_notes()
            )
            payloads = inference.received_payloads
            maintenance = _volatile(payloads[2])
            assert _MAINTENANCE in maintenance
            assert "context budget" in maintenance
            assert "Pasted log line." in maintenance
            assert "await me.history(refs=[" in _volatile(payloads[-1])
            assert "Short question" in _volatile(payloads[-1])
            assert "The user pasted a log." in _messages(payloads[-1])[1]
            assert not inference.unserved_turns


_MAINTENANCE = "This inference is Maintenance"


@pytest.mark.anyio
async def test_a_paste_stays_visible_at_its_first_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    pasted = "Pasted log line.\n" * 800
    with UnmeasuredInferenceServer(("Noted.",)) as inference:
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(context_window=12000, max_tokens=1024),),
        )
        inference.answer_when(_MAINTENANCE, "Published.")
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await converse(host, context, pasted)
            before = await view_context(server.services.runtime, ContextId(context))
            assert not before.sections.head.published_version
            assert _MAINTENANCE not in _volatile(inference.received_payloads[0])
            for i in range(1, 61):
                inference.enqueue_response(
                    code_tool_turn("Check.", f"print('Line {i}. ' * 400)")
                )
                inference.enqueue_response(f"Checked {i}.")
                await converse(host, context, f"Check batch {i}")
                state = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state, i=i: state.active_inference is None
                    and not state.sections.head.requests
                    and any(note.text == f"Checked {i}." for note in state.notes),
                    what="the batch answer and any publication",
                )
                if state.sections.head.published_version:
                    break
                before = state
            assert state.sections.head.published_version
        pages = [
            _volatile(p)
            for p in inference.received_payloads
            if _MAINTENANCE in _volatile(p)
        ]
        (page,) = pages
        gone = [
            e for e in before.sections.tail if e.id not in state.sections.tail_ids()
        ]
        assert any(pasted in entry.text for entry in gone)
        assert "Pasted log line." in page
        assert f"{len(gone)} entries leave the tail" in page
        assert all(
            f"[{e.id} {e.kind}]\n" in page and e.text[:100] in page for e in gone
        )
        assert not inference.unserved_turns


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["paste", "result", "requested", "several"])
async def test_maintenance_shows_every_entry_it_retires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    pasted = "Pasted log line.\n" * 800
    messages = [pasted] if case not in {"result", "requested"} else ["Read the log"]
    if case == "several":
        messages.extend(f"More {i}: " + pasted for i in range(3))
    turns = ["Noted."] * len(messages)
    if case in {"result", "requested"}:
        turns.insert(0, code_tool_turn("Read.", "print('result line. ' * 1200)"))
    with UnmeasuredInferenceServer((*turns, "Ready.")) as inference:
        await write_scripted_models(
            tmp_path, inference.port, (ScriptedModel(context_window=200_000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for message in messages:
                await converse(host, context, message)
            await converse(host, context, "Ready?")
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"observation_window": 1}},
                headers=headers("window", "window"),
            )
            assert changed.status_code == 200, changed.text
            before = await view_context(
                host_server_state(host.app).services.runtime, ContextId(context)
            )
        # The requested case asks for Maintenance in code. Leave room for that
        # request so the size limit does not start an earlier publication.
        window = 200_000 if case == "requested" else 12_000
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(context_window=window, max_tokens=1024),),
        )
        if case == "result":
            # The first page retires the message and code. The settlement
            # stays until the requested publication can show it.
            inference.load(("Published.", "Published again.", "Answered."))
        else:
            inference.load(("Published.", "Answered."))
        if case in {"result", "requested"}:
            inference.answer_when(
                "What next?", code_tool_turn("Tidy.", "await me.maintain('tidy')")
            )
        if case == "several":
            inference.answer_when(
                _MAINTENANCE,
                code_tool_turn(
                    "Clear.",
                    "hidden = next(e for e in me.context.tail if 'More 0:' in e['text'])\n"
                    "me.context.tail[:] = [e for e in me.context.tail if e['id'] == hidden['id']]\n"
                    "del me.context.tail[0]",
                ),
            )
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "What next?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and (
                    bool(inference.exhausted_requests)
                    or (
                        not state.sections.head.requests
                        and any(note.text == "Answered." for note in state.notes)
                    )
                ),
                what="the answer after Maintenance",
            )
        pages = [
            _volatile(p)
            for p in inference.received_payloads
            if _MAINTENANCE in _volatile(p)
        ]
        assert len(pages) == (2 if case in {"several", "result"} else 1)
        page = "\n".join(pages)
        assert sum(item.maintenance for item in state.inferences) == (
            2 if case == "result" else 1
        )
        gone = [
            entry
            for entry in before.sections.tail
            if entry.id not in state.sections.tail_ids()
        ]
        assert gone
        if case == "paste":
            assert f"{len(gone)} entries leave the tail" in page
        assert not [
            entry.id for entry in gone if f"[{entry.id} {entry.kind}]\n" not in page
        ], (len(gone), page[:300])
        if case in {"result", "requested"}:
            (result,) = [e for e in gone if "result line. " * 50 in e.text]
            assert f"[{result.id} {result.kind}]\n" in pages[-1]
            if case == "result":
                assert f"[{result.id} {result.kind}]\n" not in pages[0]
        if case == "several":
            hidden = next(e for e in before.sections.tail if "More 0:" in e.text)
            (edit,) = state.code_run_ends
            removed = next(
                line for line in edit.context_notes if line.startswith("Tail removed")
            )
            assert gone[0].id in removed and hidden.id not in removed, (
                edit.context_notes
            )
            staying = next(line for line in edit.context_notes if hidden.id in line)
            assert "no page" in staying and "later Maintenance" in staying
            assert staying in pages[1]
            assert all(
                any(f"More {i}:" in e.text for e in state.sections.tail)
                for i in range(3)
            )
        for entry in gone:
            if entry.text not in page:
                assert entry.text[:100] in page
                assert (
                    f"next: next(e for e in me.context.tail if e['id'] == {entry.id!r})"
                    in page
                )
        assert "Answered." in [note.text for note in state.notes]
        assert not inference.exhausted_requests


@pytest.mark.anyio
async def test_paged_maintenance_keeps_unread_entries_and_publishes_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail spans several pages: the first is in the prompt, the code prints
    the last and edits one entry of it, and nobody reads those between."""

    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    pastes = [f"Paste {index}: " + f"line {index}. " * 320 for index in range(8)]
    with UnmeasuredInferenceServer(tuple(f"Noted {i}." for i in range(8))) as inference:
        await write_scripted_models(
            tmp_path, inference.port, (ScriptedModel(context_window=200_000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for paste in pastes:
                await converse(host, context, paste)

        # Leave room for the native setup and package catalog plus the input,
        # but keep the tail too large for a single Maintenance page.
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(context_window=_SMALL_WINDOW, max_tokens=1024),),
        )
        inference.load(
            (
                code_tool_turn(
                    "Record the last paste's conclusion.",
                    "me.context.history.append(\n"
                    "    {'kind': 'history', 'text': 'Paste 7 was condensed.'}\n"
                    ")\nNone",
                ),
                "Maintained.",
            )
        )
        inference.hold_first_response()
        inference.answer_when(
            "Please maintain",
            code_tool_turn("Ask.", "await me.maintain('tidy the pastes')"),
        ).answer_when("Please maintain", "Asked.").answer_when(
            _MAINTENANCE,
            code_tool_turn(
                "Read the last page and condense its paste.",
                "page = me.context.tail[-6:]\n"
                "(target,) = [e for e in page if 'Paste 7:' in e['text']]\n"
                "print([e['id'] for e in page])\n"
                "target['text'] = 'Paste 7, condensed.'\n"
                "None",
            ),
        )
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            try:
                await converse(host, context, "Please maintain")
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 30.0
                )
                during = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda snapshot: (
                        snapshot.sections.head.maintenance is not None
                    ),
                    what="the staged revision",
                )
            finally:
                inference.release_first_response()
            frozen = during.sections
            staged = frozen.head.maintenance
            assert staged is not None
            condensed = next(e for e in staged.tail if e.text == "Paste 7, condensed.")
            # One edit is staged and none of it shows in the live lists.
            assert any(
                entry.id == condensed.id and "line 7." in entry.text
                for entry in frozen.tail
            )
            assert frozen.history == ()
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=_maintenance_ended,
                what="the paged Maintenance to end",
            )
        first_page = next(
            _volatile(payload)
            for payload in inference.received_payloads
            if _MAINTENANCE in _volatile(payload)
        )
        unread = [
            entry
            for entry in frozen.tail
            if entry.id not in {item.id for item in frozen.tail[-6:]}
            and f"[{entry.id} " not in first_page
        ]
        prompt_sizes = [
            tuple(len(part) for part in _messages(payload))
            for payload in inference.received_payloads
        ]
        assert "[Tail continues:" in first_page, prompt_sizes
        assert any("Paste 4:" in entry.text for entry in unread), prompt_sizes
        assert f"[{condensed.id} " not in first_page, prompt_sizes
        sections = state.sections
        kept = {entry.id: entry for entry in sections.tail}
        assert all(
            kept[entry.id] == entry
            for entry in unread
            if entry.id not in staged.leaving
        )
        assert [entry.id for entry in sections.tail] == [
            entry.id for entry in frozen.tail if entry.id not in staged.leaving
        ]
        assert kept[condensed.id].text == "Paste 7, condensed."
        assert [entry.text for entry in sections.history] == ["Paste 7 was condensed."]
        # Both staged edits became visible in the one step after the freeze.
        assert sections.head.published_version == sections.head.version
        assert sections.head.maintenance is None


_LATE = "Also: pay the invoices by card"


class _CutMaintenance(BaseModel):
    """What was committed when the Host ended during a Maintenance inference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    late_id: str
    tail: tuple[ContextEntry, ...]


async def _reach_half_done_maintenance(
    host: LaneHost, inference: QueuedInferenceServer
) -> _CutMaintenance:
    """Stage one set of edits, then hold the request that follows them."""

    context = await personal_context_id(host)
    await converse(host, context, "The invoices are due Friday")
    inference.load(("Never delivered.",))
    inference.hold_first_response()
    inference.answer_when(
        "Please tidy", code_tool_turn("Ask.", "await me.maintain('new facts')")
    ).answer_when("Please tidy", "Asked.").answer_when(
        _MAINTENANCE,
        code_tool_turn(
            "Stage half of it.",
            "me.context.standing.append({'kind': 'fact', 'text': 'Half done.'})\n"
            "me.context.history.append({'kind': 'history', 'text': 'Half.'})\n"
            "me.context.tail[:] = []\nNone",
        ),
    )
    await converse(host, context, "Please tidy")
    assert await anyio.to_thread.run_sync(inference.first_response_requested.wait, 30.0)
    late_id = await post_directed_message(host, context, _LATE)
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda snapshot: any(
            _LATE in entry.text for entry in snapshot.sections.tail
        ),
        what="the message sent during Maintenance",
    )
    staged = state.sections.head.maintenance
    assert staged is not None
    assert [entry.text for entry in staged.standing] == ["Half done."]
    assert staged.tail == ()
    return _CutMaintenance(
        context_id=context, late_id=late_id, tail=state.sections.tail
    )


def _killed_maintenance(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        async with scripted_inference(root, monkeypatch, ("Noted.",)) as inference:
            async with open_lane_host(root) as host:
                reached = await _reach_half_done_maintenance(host, inference)
                hold_host_at_cut(connection, reached.model_dump_json().encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["stop", "kill"])
async def test_maintenance_cut_off_with_its_host_leaves_no_edit_and_can_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    if ending == "kill":
        before = _CutMaintenance.model_validate_json(
            await kill_host_at_cut(_killed_maintenance, tmp_path, ending)
        )
    async with scripted_inference(tmp_path, monkeypatch, ("Noted.",)) as inference:
        if ending == "stop":
            async with open_lane_host(tmp_path) as host:
                before = await _reach_half_done_maintenance(host, inference)
            inference.release_first_response()
        context = before.context_id

        inference.load(("Card payment noted.",))
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            await view_context(server.services.runtime, ContextId(context))
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: _maintenance_ended(snapshot)
                and answered(snapshot, before.late_id),
                what="the cut off Maintenance to end and the message to be answered",
            )
            sections = state.sections
            assert sections.head.maintenance is None
            assert sections.head.published_version == 0
            assert sections.standing == ()
            assert sections.history == ()
            assert sections.tail[: len(before.tail)] == before.tail
            assert [request.reason for request in sections.head.requests] == [
                "new facts"
            ]
            (payload,) = inference.received_payloads
            assert "Half" not in "".join(_messages(payload))
            assert _LATE in _volatile(payload)

            inference.load(
                (
                    code_tool_turn("Ask.", "await me.maintain('try again')"),
                    "Asked.",
                    code_tool_turn(
                        "Curate.",
                        "me.context.history[:] = [\n"
                        "    {'kind': 'history', 'text': 'Invoices: Friday, by card.'}\n"
                        "]\nme.context.tail[:] = []\nNone",
                    ),
                    "Maintained.",
                )
            )
            await converse(host, context, "Tidy up again")
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: (
                    snapshot.sections.head.published_version > 0
                ),
                what="the second Maintenance to publish",
            )
            assert [entry.text for entry in state.sections.history] == [
                "Invoices: Friday, by card."
            ]
