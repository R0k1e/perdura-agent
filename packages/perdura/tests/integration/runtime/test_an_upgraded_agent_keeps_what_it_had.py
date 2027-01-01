"""What the last request of a released build showed, the first one after the upgrade has.

The stores are conversations v0.1.4 maintained and compacted, some compactions
failing, one with work handed to helpers and one under a Skill with permission
requests, each with the last request the release made, and an Instance with
timers, watches, cards, files and work of every kind, whose last requests stand
in its stores. Nothing here knows which Steps, names or sections must be there.
The released request says it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.lived_instance import LivedInstance, PackedInstance
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    ProviderRequest,
    ScriptedModel,
    ScriptedTurn,
    UnmeasuredInferenceServer,
    code_tool_turn,
    input_text,
    write_scripted_models,
)
from helpers.released_request import lost_sections, rebuilt_request, system_message
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
)
from perdura.kernel.context.section_rows import read_sections, sections_head
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_FIXTURE = "released_long_conversations_1"
_CONVERSATIONS = ("compaction_failed", "compaction_then_more")
_PACKED_IN = {
    **dict.fromkeys(_CONVERSATIONS, _FIXTURE),
    "delegator": "released_handed_work_1",
    "reviewer": "released_granted_work_1",
}
# The window the release ran with, and one the whole conversation fits.
_SMALL, _LARGE = 26_000, 200_000
_MAINTENANCE = "This inference is Maintenance"


class _Fact(NamedTuple):
    """Something the store holds, and the record an Agent reads it from."""

    kind: str
    record: str
    text: str


def _facts(store: Path) -> Iterator[_Fact]:
    """Every message, code, output and error of a released store."""

    with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as connection:
        for step in released_records(connection, "context.step"):
            fields = json.loads(step.body)
            ran = fields["execution"] or {}
            error = (fields["terminal"] or {}).get("error") or {}
            for kind, text in (
                ("code", ran.get("canonical_code")),
                ("output", (ran.get("text_output") or {}).get("display")),
                ("error", (error.get("developer") or {}).get("summary")),
            ):
                if text and text.strip():
                    yield _Fact(kind, step.key, text.strip())
        for posted in released_records(connection, "context.communication_message"):
            fields = json.loads(posted.body)
            content = fields["content"]
            said = content.get("text") or content.get("request", {}).get("title")
            if said:
                yield _Fact("message", posted.key, said.strip())


def _text(payload: object) -> str:
    assert isinstance(payload, dict)
    return "\n".join(
        content
        if isinstance(content := message["content"], str)
        else "\n".join(block.get("text", "") for block in content)
        for message in payload["messages"]
    )


def _named_as_readable(view: ContextView, request: str) -> set[str]:
    """The records of the entries this request leaves out by name or sums up."""

    sections = view.ask(read_sections)
    ids = [entry.id for entry in sections.tail]
    left_out = re.search(r"omitted to fit [^:]*: (e_\w+) to (e_\w+)\.", request)
    named = (
        set(ids[ids.index(left_out[1]) : ids.index(left_out[2]) + 1])
        if left_out
        else set()
    )
    return {
        source
        for entry in (*sections.history, *sections.tail)
        if entry.id in named or entry.id in request
        for source in entry.sources
    }


def _rests(view: ContextView) -> bool:
    head = view.ask(sections_head)
    return parked(view) and head.maintenance is None and not head.requests


class _Maintained(UnmeasuredInferenceServer):
    """Answers every Maintenance without an edit."""

    @property
    def order(self) -> list[str]:
        """What each request was, in the order they came."""

        return [
            "maintenance" if _MAINTENANCE in json.dumps(payload) else "answer"
            for payload in self.received_payloads
        ]

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in json.dumps(request.payload):
            return "Nothing to change."
        return super()._answer_outside_the_script(request)


class _Agreeing(_Maintained):
    """Says one word to whatever else is asked, also to a helper."""

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        return super()._answer_outside_the_script(request) or "Noted."


@pytest.mark.parametrize(
    ("conversation", "window"),
    [
        *(
            (conversation, window)
            for conversation in _PACKED_IN
            for window in (_LARGE, _SMALL)
        ),
        *((name, _LARGE) for name in ("personal", "watch", "restored", "asleep")),
    ],
)
@pytest.mark.usefixtures("recorded_zone")
async def test_every_section_of_the_last_released_request_has_its_place(
    conversation: str, window: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if conversation in ("personal", "watch", "restored", "asleep"):
        packed: PackedInstance = LivedInstance(tmp_path, monkeypatch)
        context = ContextId(packed.ids[f"{conversation}_id"])
        before = rebuilt_request(context_store_path(packed.root, context))
    else:
        packed = PackedInstance(_PACKED_IN[conversation], tmp_path, monkeypatch)
        context = ContextId(packed.ids[f"{conversation}_id"])
        before = json.loads((tmp_path / "last_requests.json").read_text())[conversation]
    told = system_message(context_store_path(packed.root, context))
    shown = [
        fact
        for fact in _facts(context_store_path(packed.root, context))
        if fact.text in before
    ]
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with _Agreeing([]) as inference:
        await write_scripted_models(
            packed.root, inference.port, (ScriptedModel(context_window=window),)
        )
        async with packed.opened() as host:
            original = await view_context(
                host_server_state(host.app).services.runtime, context
            )
            await converse(host, str(context), "What did you do?")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_rests,
                what="the Agent to answer",
            )
    first = next(
        text
        for text in map(_text, inference.received_payloads)
        if f"\n[Agent]\nContext {context}," in text
    )
    assert first.count("[Current state]\n") == 1
    assert first.index("[Current state]\n") < first.index("[Input]\n")
    if "[Tail continues:" in first:
        assert "me.context.tail" in first
        first_page_sources = {
            source for entry in original.sections.tail for source in entry.sources
        }
    else:
        first_page_sources = set()
    readable = _named_as_readable(original, first) | first_page_sources
    assert lost_sections(f"{told}\n\n{before}", first) == []
    assert [
        (fact.kind, fact.record, fact.text[:80])
        for fact in shown
        if fact.text not in first and fact.record not in readable
    ] == []


@pytest.mark.parametrize(
    ("conversation", "window", "order"),
    [
        ("compaction_failed", _LARGE, ["answer"]),
        # Its released steps are past the ceiling, whatever room they take.
        ("compaction_then_more", _LARGE, ["answer", "maintenance"]),
        *((name, _SMALL, ["maintenance", "answer"]) for name in _CONVERSATIONS),
    ],
)
async def test_the_first_request_has_what_the_last_released_one_showed(
    conversation: str,
    window: int,
    order: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packed = PackedInstance(_FIXTURE, tmp_path, monkeypatch)
    context = ContextId(packed.ids[f"{conversation}_id"])
    before = json.loads((tmp_path / "last_requests.json").read_text())[conversation]
    shown = [
        fact
        for fact in _facts(context_store_path(packed.root, context))
        if fact.text in before
    ]
    kinds = {fact.kind for fact in shown}
    assert {"code", "message"} <= kinds, "The released request shows no work"

    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with _Maintained(["Noted.", "Noted again."]) as inference:
        await write_scripted_models(
            packed.root, inference.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(packed.root) as host:
            assert inference.request_count == 0
            original = await view_context(
                host_server_state(host.app).services.runtime, context
            )
            await converse(host, str(context), "What did you do?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: "answer" in inference.order and _rests(view),
                what="the Agent to answer",
            )
            assert inference.order == order
            await converse(host, str(context), "And before that?")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_rests,
                what="the Agent to answer again",
            )
    # One crossing has one Maintenance, and each message one answer.
    assert inference.order == [*order, "answer"]
    first = _text(inference.received_payloads[order.index("answer")])
    readable = _named_as_readable(state, first)
    missing = [
        (fact.kind, fact.record, fact.text[:80])
        for fact in shown
        if fact.text not in first
        and fact.record not in readable
        and fact.record not in first
    ]
    if order[0] == "maintenance":
        page = _text(inference.received_payloads[0])
        gone = [
            entry
            for entry in original.sections.tail
            if entry.id not in state.sections.tail_ids()
        ]
        unseen = [
            entry.id for entry in gone if f"[{entry.id} {entry.kind}]\n" not in page
        ]
        assert not unseen and not missing, (len(unseen), len(missing))
    assert missing == []


@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_a_permission_request_left_open_is_still_answered(
    decision: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = PackedInstance(_PACKED_IN["reviewer"], tmp_path, monkeypatch)
    context = ContextId(packed.ids["reviewer_id"])
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with _Agreeing([]) as inference:
        await write_scripted_models(packed.root, inference.port, (ScriptedModel(),))
        async with packed.opened() as host:
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            (asked,) = attention.json()["pending_requests"]
            assert "discord" in json.dumps(asked)
            answer = await host.http.post(
                f"/ui-api/v1/contexts/{context}/channels/messages/respond",
                json={
                    "channel_id": asked["channel_id"],
                    "reply_to_message_id": asked["message_id"],
                    "response": {"intent": "approval", "decision": decision},
                },
                headers=headers("answer-released", "answer-released"),
            )
            assert answer.status_code == 200, answer.text
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: inference.request_count > 0 and _rests(view),
                what="the Agent to read the answer",
            )
    (request,) = map(_text, inference.received_payloads)
    (reply,) = re.findall(rf"replying to {asked['message_id']}:\n(.*)", request)
    assert f'"decision": "{decision}"' in reply


@pytest.mark.parametrize("window", [8000, 16000, 26000, 32000, 64000])
@pytest.mark.parametrize("upgrade", [True, False])
async def test_catalog_leaves_room_for_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: int, upgrade: bool
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    packed = PackedInstance(_FIXTURE, tmp_path, monkeypatch) if upgrade else None
    root = packed.root if packed else tmp_path
    setup = (
        code_tool_turn("Remember.", "await me.maintain('record')"),
        "Requested.",
        code_tool_turn(
            "Record.",
            "me.context.standing.append({'kind': 'note', 'text': 'Keep the ledger.'})\nme.context.history.append({'kind': 'history', 'text': 'Counted the boxes.'})",
        ),
        "Published.",
    )
    provider = (
        _Maintained(("Seen.", "Confirmed."))
        if packed
        else UnmeasuredInferenceServer((*setup, "Seen.", "Confirmed."))
    )
    with provider as server:
        await write_scripted_models(
            root, server.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(root) as host:
            context = (
                packed.ids["compaction_then_more_id"]
                if packed
                else await personal_context_id(host)
            )
            if packed:
                await converse(host, context, "Read the ledger")
            else:
                await converse(host, context, "Remember the ledger")
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: (
                        state.sections.head.published_version > 0 and _rests(state)
                    )
                    or bool(server.exhausted_requests),
                    what="the notes to publish",
                )
                await converse(host, context, "Read the ledger")
            await converse(host, context, "Check the ledger")
        requests = [
            p for p in server.received_payloads if f"Context {context}," in _text(p)
        ]
        first, last = [
            p for p in requests if "This inference is Maintenance" not in _text(p)
        ][-2:]
        end = next(
            i for i, m in enumerate(first["messages"]) if "[Input]" in str(m["content"])
        )
        if "earlier tail entries omitted" in _text(last):
            assert first["messages"][:2] == last["messages"][:2]
            assert "me.context.tail" in _text(last)
        else:
            assert first["messages"][:end] == last["messages"][:end]
        assert all("update]\n[Capabilities]" not in _text(p) for p in requests)
        for before, after in pairwise(requests):
            if "This inference is Maintenance" not in _text(before):
                assert before["messages"][0] == after["messages"][0]
        system = first["messages"][0]["content"]
        assert "module " in system
        assert ("Use man(target)" in system) == (
            window <= (32000 if packed else 26000)
        ), (
            window,
            upgrade,
            len(system),
        )
        assert "Read the ledger" in input_text(first), (
            _text(first)[-500:],
            len(requests),
        )
        notes = (
            ("Early rounds: notes were written, read and added up.",)
            if packed
            else ("Keep the ledger.", "Counted the boxes.")
        )
        assert all(note in _text(first) for note in notes), (
            window,
            len(system),
            _text(first)[len(system) : len(system) + 1200],
        )
        assert not server.unserved_turns


class _Refused(_Maintained):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in _text(request.payload):
            return ProviderRefusal(
                status=400,
                body={
                    "error": {
                        "message": "Context too long",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize("refused", [True, False])
async def test_upgraded_work_leaves_room_for_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    packed = PackedInstance(_FIXTURE, tmp_path, monkeypatch)
    context = packed.ids["compaction_then_more_id"]
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    tasks = [
        "Short check ".ljust(300, "a"),
        "Read these lines ".ljust(15000, "b"),
        "Long paste ".ljust(60000, "c"),
    ]
    provider = _Refused if refused else _Maintained
    with provider(["Noted."] * len(tasks)) as server:
        await write_scripted_models(
            packed.root, server.port, (ScriptedModel(context_window=32000),)
        )
        async with open_lane_host(packed.root) as host:
            for i, task in enumerate(tasks):
                await post_directed_message(host, context, task)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda view, i=i: server.order.count("answer") > i
                    and _rests(view),
                    what="the message to be answered",
                )
        answers = [
            _text(p) for p in server.received_payloads if _MAINTENANCE not in _text(p)
        ]
        assert not server.unserved_turns
        assert len(answers) == 3
        assert all(len(t) <= 48000 for t in answers)
        assert tasks[0] in answers[0], (server.order, answers[0][-220:])
        for task, answer in zip(tasks, answers, strict=True):
            assert answer.count(task[:300]) == 1
            assert "from the person:\n" + task[:300] in answer
        assert tasks[2][:5000] in answers[2], (server.order, answers[2][-200:])
        assert tasks[1][:5000] in answers[1]
        assert server.order[0] == "maintenance"
