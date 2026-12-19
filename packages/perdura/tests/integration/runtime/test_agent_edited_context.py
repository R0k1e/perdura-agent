"""The Agent edits its own context; Maintenance rewrites it as a whole.

Each test drives a native Host with a scripted provider and reads what the
provider was sent: the system message, the stable first user message (the
Context's role, standing context and work history, whose ends are the cache
breakpoints) and the volatile second one (tail, current state, input).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    code_tool_turn,
    scripted_inference,
    write_scripted_models,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES

pytestmark = pytest.mark.contract_family("runtime.execution")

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
    return _messages(payload)[2]


def _maintenance_ended(state: ContextState) -> bool:
    return any(
        is_idle_maintenance(run.invocation) and run.phase in SETTLED_RUN_PHASES
        for run in state.runs
    )


@pytest.mark.anyio
async def test_a_tail_prune_and_a_state_edit_apply_at_the_next_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="both CodeRuns to settle",
            )
            folding = state.code_runs.settled[-1]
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
            assert "[var:export_rows variable]" in _volatile(before)
            assert "Raw export" not in _volatile(after)
            assert "Export loaded: 200 rows." in _volatile(after)
            assert "[var:export_rows variable]" not in _volatile(after), (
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
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
            assert "[var:counter variable]" not in _volatile(payloads[hidden])
            assert "[var:counter variable]" in _volatile(payloads[-1])


@pytest.mark.anyio
async def test_required_state_cannot_be_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Track the invoice review.",
                "item = await work.create('Review invoices', done_when='All checked')\n"
                "await item.start()\nitem.work_item_id",
            ),
            "Tracked.",
            code_tool_turn("Hide every state entry.", "me.context.state.clear()\nNone"),
            "Cleared.",
            "Still tracked.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Track the invoice review")
            await converse(host, context, "Clear your state")
            await converse(host, context, "What are you doing?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_runs.settled) == 2,
                what="both CodeRuns to settle",
            )
            notes = state.code_runs.settled[-1].context_notes
            assert any(note.startswith("Restored work:") for note in notes), notes
            assert "Review invoices" in _volatile(inference.received_payloads[-1])


@pytest.mark.anyio
async def test_maintenance_publishes_its_revision_and_keeps_messages_sent_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
            sections = settled.context_sections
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
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
            sections = state.context_sections
            assert sections.head.maintenance is None
            assert sections.standing == ()
            assert any("Tidy up when you can" in entry.text for entry in sections.tail)
            assert [request.reason for request in sections.head.requests] == ["tidy up"]


@pytest.mark.anyio
async def test_an_entry_names_the_records_it_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
                predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                what="the CodeRun to settle",
            )
            (settled,) = state.code_runs.settled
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

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
                            snapshot.context_sections.head.published_version > 0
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


@pytest.mark.anyio
async def test_an_over_budget_context_completes_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    pasted = "Pasted log line.\n" * 800
    with QueuedInferenceServer(
        (
            "Noted.",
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
            tmp_path, inference.port, (ScriptedModel(context_window=3000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, pasted)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: (
                    snapshot.context_sections.head.published_version > 0
                ),
                what="Maintenance over budget to publish",
            )
            await converse(host, context, "Short question")
            payloads = inference.received_payloads
            assert "earlier tail entries omitted to fit the context budget" in (
                _volatile(payloads[0])
            )
            maintenance = payloads[1]
            assert "This inference is Maintenance" in _volatile(maintenance)
            assert "context budget" in _volatile(maintenance)
            assert "omitted" not in _volatile(payloads[-1])
            assert "The user pasted a log." in _messages(payloads[-1])[1]
