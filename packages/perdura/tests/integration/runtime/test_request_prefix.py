"""Observe the bytes sent by a Host across turns and publication."""

import json
from itertools import pairwise
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    ProviderRefusal,
    code_tool_turn,
    input_text,
    scripted_inference,
)
from mcp.server.fastmcp import FastMCP
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.execution import code_inference
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChooseOneResponse,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk import ContextId as SdkContextId

pytestmark = pytest.mark.anyio


def _messages(payload: object) -> list[dict]:
    assert isinstance(payload, dict)
    return payload["messages"]


def _message_bytes(messages: list[dict]) -> bytes:
    return b"".join(json.dumps(m, ensure_ascii=False).encode() for m in messages)


def _prefix(payload: object) -> bytes:
    messages = _messages(payload)
    end = next(i for i, m in enumerate(messages) if "[Input]" in str(m["content"]))
    return _message_bytes(messages[:end])


async def test_prefix_survives_edit_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Edit the first note.",
                "me.context.tail[0]['text'] = 'Rewritten'\nawait skill.activate('plugin-authoring')",
            ),
            code_tool_turn("Check the server.", "await mcp_counting.list()"),
            "Done.",
            "Again.",
            "Back.",
            code_tool_turn(
                "Ask for a color.",
                "card = me.dashboard.request_choice('Color?', ['blue', 'red'])\nawait card",
                background=True,
            ),
            "Asked.",
            "Answered.",
            "Next.",
            "Delegated.",
            "Received.",
            "Acknowledged.",
            "Final.",
        ),
    ) as inference:
        inference.answer_when(
            "Delegate the check",
            code_tool_turn(
                "Delegate.",
                "helper = await agents.create('Check the total')\nawait helper.delegate('Check the figures')",
            ),
        )
        async with (
            running_mcp_fixture(FastMCP("counting", stateless_http=True)) as url,
            open_lane_host(tmp_path) as host,
        ):
            context = await permitted_workspace_context(host)
            path = f"/ui-api/v1/contexts/{context}/plugins/tool-mcp/config"
            current = await host.http.get(path)
            declared = await host.http.patch(
                path,
                json={
                    "expected_revision": current.json()["revision"],
                    "values": {
                        "servers": [
                            {
                                "name": "counting",
                                "transport": "streamable-http",
                                "url": url,
                            }
                        ],
                        "mcp_eager_activation": True,
                    },
                    "removals": [],
                },
                headers=headers("server", "server"),
            )
            assert declared.status_code == 200, declared.text
            rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text("Check the original invoice.")
            await converse(host, context, "First note")
            rules.write_text("Check the revised invoice.")
            state = await view_context(
                host_server_state(host.app).services.runtime, context
            )
            assert inference.received_payloads, str(state.inferences[-1].lifecycle)
            await converse(host, context, "Next note")
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "profile": {"user_timezone": "Asia/Tokyo"},
                    "execution": {"sandbox": "read-only"},
                },
                headers=headers("zone", "zone"),
            )
            assert changed.status_code == 200
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "Last note")
            await post_directed_message(host, context, "Ask me")
            server = host_server_state(host.app)
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    isinstance(m.content, InteractionRequestContent)
                    for m in state.messages
                )
                and state.active_inference is None,
                what="the card",
            )
            (card,) = [
                m
                for m in waiting.messages
                if isinstance(m.content, InteractionRequestContent)
            ]
            (
                await host.sdk.interactions.respond(
                    SdkContextId(context),
                    InteractionReply(
                        channel_id=str(operator_channel_id(ContextId(context))),
                        reply_to_message_id=str(card.message_id),
                        response=ChooseOneResponse(
                            intent=InteractionIntent.CHOOSE_ONE, selected_value="red"
                        ),
                    ),
                    idempotency_key=IdempotencyKey("color"),
                )
            ).unwrap()
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 3
                and state.active_inference is None,
                what="the answer",
            )
            await converse(host, context, "Check again")
            await converse(host, context, "Delegate the check")
            await converse(host, context, "Final note")
            final = await view_context(server.services.runtime, context)
            assert len(final.code_run_ends) == 4
            assert all(
                end.outcome.value == "succeeded" for end in final.code_run_ends
            ), [end.traceback for end in final.code_run_ends]
        payloads = [
            payload
            for payload in inference.received_payloads
            if f"Context {context}," in str(_messages(payload)[1])
        ]
        first, second, _, third, fourth = payloads[:5]
        assert _messages(second)[: len(_messages(first))] == _messages(first)
        assert b"First note" in _prefix(first)
        assert b"Check the revised invoice." in _prefix(third)
        assert b"mcp_counting" in _prefix(third)
        assert b"plugin-authoring" in _prefix(third)
        assert b"Check the figures" in _prefix(payloads[-1])
        assert b"Asia/Tokyo" in _prefix(fourth)
        for before, after in pairwise(payloads):
            if any(m["role"] == "assistant" for m in _messages(after)):
                assert _messages(after)[: len(_messages(before))] == _messages(before)
                continue
            assert _prefix(after).startswith(_prefix(before))
            assert b"from the person:\\nFirst note" in _prefix(after)


async def test_the_next_edit_reads_the_waiting_tail_until_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "Recorded.",
            code_tool_turn(
                "Condense.",
                "first, second, target = me.context.tail[:3]\n"
                "removed = [first['id'], second['id']]\n"
                "print(*removed, target['id'])\n"
                "del me.context.tail[:2]\n"
                "target['text'] = 'Draft'\n"
                "me.context.tail.append({'text': 'Keep this note'})",
            ),
            "Drafted.",
            code_tool_turn(
                "Revise.",
                "tail = me.context.tail\n"
                "row = next(e for e in tail if e['id'] == target['id'])\n"
                "print(row['text'])\n"
                "print(any(e['id'] in removed for e in tail))\n"
                "print(any(e['text'] == 'Keep this note' for e in tail))\n"
                "row['text'] += ' approved'\n"
                "await me.maintain('publish')",
            ),
            "Revised.",
            "Published.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Initial record")
            await converse(host, context, "Condense the record")
            await converse(host, context, "A late delivery")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: view.sections.head.published_version > 0,
                what="both edits to publish",
            )
            first, second = state.code_run_ends
            assert first.outcome.value == "succeeded", first.traceback
            assert second.outcome.value == "succeeded", second.traceback
            assert second.stdout_tail.splitlines() == ["Draft", "False", "True"]
            dropped, forgotten, target = first.stdout_tail.split()
            tail = {entry.id: entry.text for entry in state.sections.tail}
            assert dropped not in tail and forgotten not in tail
            assert tail[target] == "Draft approved"
            assert "Keep this note" in tail.values()
            assert sum("A late delivery" in text for text in tail.values()) == 1
            before, after, next_turn, revised = inference.received_payloads[1:5]
            for start, end in ((before, after), (next_turn, revised)):
                assert _message_bytes(_messages(end)).startswith(
                    _message_bytes(_messages(start))
                )
            assert _prefix(next_turn).startswith(_prefix(after))


async def test_publication_keeps_ten_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = [code_tool_turn(f"Step {i}", f"print('result-{i:02}')") for i in range(12)]
    turns[1] = code_tool_turn(
        "Remember the first ID.",
        "old_id = next(e['sources'][0] for e in me.context.tail if e['kind'] == 'code')\nprint('result-01')",
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            *turns,
            "Finished.",
            "Published.",
            code_tool_turn(
                "Read the first result.", "print(await me.history(refs=[old_id]))"
            ),
            "Next.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"observation_window_ceiling": 12}},
                headers=headers("marks", "marks"),
            )
            assert changed.status_code == 200, changed.text
            await converse(host, context, "Count")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not any(r.urgent for r in state.sections.head.requests),
                what="publication",
            )
            await converse(host, context, "Continue")
        assert len(inference.received_payloads) == 16
        assert "retention" in str(inference.received_payloads[-3])
        tail = _prefix(inference.received_payloads[-2])
        assert "result-00" in str(
            _messages(inference.received_payloads[-1])[-1]["content"]
        )
        assert [i for i in range(12) if f"result-{i:02}".encode() in tail] == list(
            range(2, 12)
        )
        assert b"Finished." in tail
        assert b"print('result-02')" not in tail
        assert b"print('result-03')" in tail
        assert b"result-02" in _prefix(inference.received_payloads[-3])
        frozen = "".join(
            str(m["content"]) for m in _messages(inference.received_payloads[-3])[2:-1]
        )
        retained = "".join(
            str(m["content"]) for m in _messages(inference.received_payloads[-2])[2:-1]
        )
        kept = frozen[frozen.index("stdout:\nresult-02") :].partition(" update]")[0]
        assert kept.rpartition("\n\n[")[0] in retained
        assert "[var:old_id]" in retained
        assert " update]" not in retained


async def test_large_answers_keep_only_the_newest_steps_that_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = [f"page-{i:02} " + str(i) * 24_000 for i in range(10)]
    turns = tuple(
        code_tool_turn(f"Keep {i}", f"page = {page!r}") for i, page in enumerate(pages)
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            *turns,
            code_tool_turn("Request upkeep", "await me.maintain('pages')"),
            "Finished.",
            "Published.",
            "Read.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Keep the pages")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="the large steps to publish",
            )
            await converse(host, context, "Review")
    prefix = _prefix(inference.received_payloads[-1])
    # The default 128k window reserves 32k for the answer. Six pages
    # alone would fill half the remaining 288k characters, before framing.
    assert [page for page in pages if page.encode() in prefix] == pages[-5:]


async def test_host_reads_released_execution_settings(tmp_path: Path) -> None:
    path = instance_config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("runtime:\n  execution:\n    code_context_keep_steps: 7\n")
    async with open_lane_host(tmp_path) as host:
        assert await permitted_workspace_context(host)


async def test_publication_replaces_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "Ready.",
            code_tool_turn("Refresh.", "await me.maintain('refresh')"),
            "Requested.",
            "Published.",
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Start")
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"subagents_enabled": False}},
                headers=headers("disable", "disable"),
            )
            assert changed.status_code == 200, changed.text
            await converse(host, context, "Refresh")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="publication",
            )
            await converse(host, context, "Review")
        first, last = inference.received_payloads[0], inference.received_payloads[-1]
        assert "agents.create" in str(_messages(first)[0])
        assert "agents.create" not in str(_messages(last)[0])


async def test_message_between_render_and_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path, monkeypatch, ("Ready.", "Read.", "Done.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text("Original instruction.")
            await converse(host, context, "Start")
            rules.write_text("Revised instruction.")
            record = code_inference.record_inference_prompt

            async def deliver_then_record(*args, **kwargs):
                monkeypatch.setattr(code_inference, "record_inference_prompt", record)
                await post_directed_message(host, context, "Late delivery")
                await record(*args, **kwargs)

            monkeypatch.setattr(
                code_inference, "record_inference_prompt", deliver_then_record
            )
            await converse(host, context, "Check")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None,
                what="the late delivery",
            )
            if not inference.unserved_turns:
                inference.enqueue_response("Next.")
            await converse(host, context, "Next")
        before, after = map(_prefix, inference.received_payloads[1:3])
        assert b"Revised instruction." in before
        assert b"Late delivery" in after
        assert after.startswith(before)


@pytest.mark.parametrize("delegated", [False, True])
async def test_continuation_has_the_original_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delegated: bool
) -> None:
    task = "Count the blue tiles"
    turns = tuple(code_tool_turn(f"Count {i}", f"print({i})") for i in range(11))
    if not delegated:
        turns = (
            code_tool_turn(
                "Begin.",
                "await me.get(me.context.tail[0]['sources'][0]).reply('I am starting')",
            ),
            *turns,
        )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            *(("Started.", "Ready.") if delegated else ()),
            *(() if delegated else turns),
            "Published.",
            "Finished.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"observation_window_ceiling": 10}},
                headers=headers("marks", "marks"),
            )
            assert changed.status_code == 200, changed.text
            if delegated:
                for turn in turns:
                    inference.answer_when(task, turn)
                inference.answer_when(
                    "Delegate",
                    code_tool_turn(
                        "Delegate.",
                        "helper = await agents.create('Count tiles')\nawait helper.delegate('Count the blue tiles')",
                    ),
                )
                await post_directed_message(host, context, "Delegate")
            else:
                await post_directed_message(host, context, task)
            await inference.await_script_consumed()
            if not delegated:
                state = await view_context(
                    host_server_state(host.app).services.runtime, context
                )
                assert any(
                    m.reply_to is not None and "I am starting" in str(m.content)
                    for m in state.messages
                ), [end.traceback for end in state.code_run_ends]
        continued = [
            payload
            for payload in inference.received_payloads
            if "You were working on" in input_text(payload)
        ]
        assert continued
        if delegated:
            current = str(_messages(continued[0])[-1]["content"]).split("[Input]\n", 1)[
                1
            ]
            named = json.loads(current.splitlines()[0])
            message_id = named["continue"]["message_id"]
            assert current.count(message_id) == 1, current
        assert str(_messages(continued[0])).count(task) == 1, [
            line
            for message in _messages(continued[0])
            for line in str(message["content"]).splitlines()
            if task in line
        ]


async def test_ten_answers_after_a_long_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = tuple(
        code_tool_turn(f"Count {i}", f"print('answer-{i:02}')") for i in range(27)
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "First.",
            "Second.",
            "Third.",
            *turns,
            "Long answer.",
            *(f"Short answer {i}" for i in range(10)),
            "Published.",
            "Read.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            for i in range(14):
                await converse(host, context, f"Task {i}")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="the 41st answer to trigger publication",
            )
            await converse(host, context, "Read")
        tail = _prefix(inference.received_payloads[-1])
        answers = (
            [f"answer-{i:02}" for i in range(27)]
            + ["Long answer."]
            + [f"Short answer {i}" for i in range(10)]
        )
        assert [a for a in answers if a.encode() in tail] == answers[-10:]
        assert b"Task 3" not in tail


async def test_four_publications_remove_old_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upkeep = code_tool_turn("Maintain.", "await me.maintain('review')")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Ask.",
                "card = me.dashboard.request_choice('Color?', ['blue', 'red'])\nawait card",
                background=True,
            ),
            "Asked.",
            "Answer read.",
            code_tool_turn(
                "Reply.",
                "await me.get(next(e for e in me.context.tail if 'Reply to this' in e['text'] and e['kind'] == 'message')['sources'][0]).reply('Done')",
            ),
            "Replied.",
            code_tool_turn("Send.", "await me.dashboard.send('Sent')"),
            "Sent.",
            *(f"Note {i}" for i in range(10)),
            *((upkeep, "Requested.", "Published.") * 4),
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Ask about color")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    isinstance(m.content, InteractionRequestContent)
                    for m in state.messages
                )
                and state.active_inference is None,
                what="the card",
            )
            card = next(
                m
                for m in waiting.messages
                if isinstance(m.content, InteractionRequestContent)
            )
            (
                await host.sdk.interactions.respond(
                    SdkContextId(context),
                    InteractionReply(
                        channel_id=str(operator_channel_id(ContextId(context))),
                        reply_to_message_id=str(card.message_id),
                        response=ChooseOneResponse(
                            intent=InteractionIntent.CHOOSE_ONE, selected_value="red"
                        ),
                    ),
                    idempotency_key=IdempotencyKey("answer"),
                )
            ).unwrap()
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 1
                and state.active_inference is None
                and all(not item.unowned for item in state.open_inputs),
                what="the request that reads the card answer",
            )
            await converse(host, context, "Reply to this")
            await converse(host, context, "Send a message")
            for i in range(10):
                await converse(host, context, f"New note {i}")
            version = 0
            for i in range(4):
                await converse(host, context, f"Review {i}")
                state = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: state.active_inference is None
                    and not state.sections.head.requests,
                    what="publication",
                )
                assert state.sections.head.published_version > version
                version = state.sections.head.published_version
            old = {
                str(m.message_id) for m in state.messages[: len(waiting.messages) + 6]
            }
            assert not old.intersection(
                source for e in state.sections.tail for source in e.sources
            )
            assert len(state.sections.head.steps) == 10
            assert not inference.unserved_turns
            assert all(end.outcome.value == "succeeded" for end in state.code_run_ends)


async def test_a_page_reuses_the_beginning_after_an_instruction_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            "Ready.",
            code_tool_turn("Tidy.", "await me.maintain('tidy')"),
            "Asked.",
            "Published.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            rules = context_workspace_root(tmp_path, ContextId(context)) / "AGENTS.md"
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text("Use the first ledger.")
            await converse(host, context, "Start")
            rules.write_text("Use the second ledger.")
            await converse(host, context, "Tidy up")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="publication",
            )
        before, page = inference.received_payloads[-2:]
        assert "This inference is Maintenance" in str(page)
        assert "Use the second ledger." in str(page)
        assert _message_bytes(_messages(page)[:2]) == _message_bytes(
            _messages(before)[:2]
        )
        assert "Use the first ledger." in str(_messages(page)[1])


@pytest.mark.parametrize("failed", [False, True])
async def test_state_changes_once_per_inference_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    page = (
        ProviderRefusal(
            status=400,
            body={"error": {"message": "Refused.", "type": "invalid_request_error"}},
        )
        if failed
        else "Published."
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Set.", "counter = 1"),
            "Set.",
            code_tool_turn("Change.", "counter = 2"),
            "Changed.",
            code_tool_turn("Delete.", "del counter"),
            "Deleted.",
            "Same.",
            code_tool_turn("Create.", "for i in range(40): globals()[f'v{i:02}'] = i"),
            "Created.",
            code_tool_turn("Tidy.", "await me.maintain('tidy')"),
            "Asked.",
            page,
            "Seen.",
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await converse(host, context, "Set it")
            await converse(host, context, "Change it")
        async with open_lane_host(tmp_path) as host:
            for message in ("Delete it", "Same again", "Make forty", "Tidy"):
                await converse(host, context, message)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.maintenance_end > 0,
                what="the Maintenance to end",
            )
            await converse(host, context, "Show the state")
            await converse(host, context, "Again")
            state = await view_context(
                host_server_state(host.app).services.runtime, context
            )
        requests = [
            p
            for p in inference.received_payloads
            if not any(m["role"] == "tool" for m in _messages(p))
            and "This inference is Maintenance" not in str(p)
        ]

        def stable(p: object) -> bytes:
            return _message_bytes(_messages(p)[:-1])

        def additions(before: object, after: object) -> str:
            assert stable(after).startswith(stable(before))
            return stable(after)[len(stable(before)) :].decode()

        set_row, changed, gone, same, forty = [
            additions(a, b) for a, b in pairwise(requests[:6])
        ]
        assert "[var:counter] counter: int = 1" in set_row
        assert "[var:counter] counter: int = 2" in changed
        assert "var:counter withdrawn" in gone
        assert "var:counter" not in same
        assert all(
            text.count(" update]") == 1 for text in (set_row, changed, gone, forty)
        )
        assert forty.count("[var:v") == 40
        assert stable(requests[-2]).count(b"[Current state]") == 1
        assert stable(requests[-2]).count(b"[var:v") == 40
        assert b"var:counter" not in stable(requests[-2])
        assert b"[var:v" not in additions(requests[-2], requests[-1]).encode()
        assert not any(
            "var:counter" in e.text for e in state.sections.tail if e.kind == "update"
        )
        assert not inference.unserved_turns
