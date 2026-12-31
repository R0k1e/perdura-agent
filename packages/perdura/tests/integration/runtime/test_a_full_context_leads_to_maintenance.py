"""An inference whose context is full ends, Maintenance runs, the work goes on.

The scripted provider answers by what a request asks, as a model would: it
maintains when asked to, and otherwise takes the next step of one job whose
every step posts a message and prints a large output.
"""

from __future__ import annotations

import json
import re
import threading
from itertools import pairwise
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, InferenceReadFacts
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state, wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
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
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": "This model's maximum context length was exceeded",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)
_MAINTENANCE = "This inference is Maintenance"
_JOB = "Write the eight chapters"
# Tokens that hold the prompt and several chapters, and never all eight.
_WINDOW = 15_000
# The characters the Runtime counts for one token of the window.
_CHARS_PER_TOKEN = 3


def _texts(payload: object) -> list[str]:
    assert isinstance(payload, dict)
    sent = payload["messages"]
    assert isinstance(sent, list)
    return [str(message["content"]) for message in sent]


def _input(payload: object) -> str:
    """What the request says its inference answers."""

    volatile = next(text for text in _texts(payload) if "[Input]" in text)
    return volatile[volatile.rindex("[Input]") :]


def _size(payload: object) -> int:
    assert isinstance(payload, dict)
    calls = sum(
        len(call["function"]["arguments"])
        for message in payload["messages"]
        for call in message.get("tool_calls") or ()
    )
    return calls + sum(len(text) for text in _texts(payload))


class _Writer(UnmeasuredInferenceServer):
    """A model that writes chapters one by one and maintains when asked to."""

    def __init__(self, *, chapters: int, output: int) -> None:
        super().__init__(())
        self.chapters = chapters
        self.output = output
        self.written = 0
        self.refuse_after: int | None = None
        self.refusals = 0
        self.refuse_maintenance = False
        self.finished = False
        self.job_id = ""
        self.channel = ""
        self.pause_at: int | None = None
        self.paused_at_kind = ""
        self.paused = threading.Event()
        self.released = threading.Event()
        self.kinds: list[str] = []
        self._lock = threading.Lock()

    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        with self._lock:
            return self._answer(request.payload)

    def _answer(self, payload: object) -> ScriptedTurn:
        looped = any(m["role"] == "assistant" for m in payload["messages"])
        if _MAINTENANCE in _input(payload):
            self.kinds.append("maintenance")
            if self.refuse_maintenance:
                return _OVERFLOW
            if looped:
                return "Maintained."
            return code_tool_turn(
                "Keep the count.",
                "me.context.history.append(\n"
                f"    {{'kind': 'history', 'text': 'Chapters written: {self.written}'}}\n"
                ")\n"
                "me.context.tail[:] = [\n"
                "    entry for entry in me.context.tail\n"
                "    if entry['kind'] == 'message' and 'Chapter' not in entry['text']\n"
                "]\nNone",
            )
        if "Thank you" in "".join(_texts(payload)[2:]) and not self._asks_for_chapters(
            payload
        ):
            self.kinds.append("message")
            return "Noted."
        self.kinds.append("chapter" if looped else "first chapter")
        if self.refuse_after == self.written and self.refusals:
            self.refusals -= 1
            return _OVERFLOW
        if self.written == self.chapters:
            self.finished = True
            return "All chapters are written."
        if self.written == self.pause_at:
            self.paused_at_kind = self.kinds[-1]
            self.paused.set()
            assert self.released.wait(60.0)
        self.written += 1
        return code_tool_turn(
            f"Chapter {self.written}.",
            "from perdura.abi.tool.communication_message import send_to_channel\n"
            f"await send_to_channel({self.channel!r}, 'Chapter {self.written}')\n"
            f"print(str({self.written}) * {self.output})",
        )

    def _asks_for_chapters(self, payload: object) -> bool:
        return self.job_id in _input(payload)


def _chapters(state: ContextView) -> list[str]:
    return [
        message.content.text
        for message in state.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text.startswith("Chapter ")
    ]


def _is_maintenance(state: ContextView, fact: InferenceReadFacts) -> bool:
    admission = state.inference_at(fact.inference_id)
    return admission is not None and admission.maintenance


def _work_ended(server: _Writer, state: ContextView) -> bool:
    return (
        state.active_inference is None
        and not state.open_code_runs
        and (
            server.finished
            or any(
                fact.phase is RunPhase.FAILED and not _is_maintenance(state, fact)
                for fact in state.inference_facts
            )
        )
        and not any(request.urgent for request in state.sections.head.requests)
    )


@pytest.fixture(autouse=True)
def scripted_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)


async def _write_chapters(
    root: Path,
    server: _Writer,
    *,
    window: int,
    late: str | None = None,
    factors: dict[str, float] | None = None,
) -> ContextView:
    await write_scripted_models(
        root, server.port, (ScriptedModel(context_window=window, max_tokens=1024),)
    )
    async with open_lane_host(root) as host:
        if factors is not None:
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": factors},
                headers=headers("factors", "factors"),
            )
            assert changed.status_code == 200, changed.text
        context = await personal_context_id(host)
        server.channel = str(operator_channel_id(ContextId(context)))
        server.job_id = "Unknown until posted"
        server.job_id = await post_directed_message(host, context, _JOB)
        late_id: str | None = None
        if late is not None:
            try:
                assert await anyio.to_thread.run_sync(server.paused.wait, 60.0)
                late_id = await post_directed_message(host, context, late)
            finally:
                server.released.set()
        return await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda state: _work_ended(server, state)
            and (late_id is None or answered(state, late_id)),
            what="the chapters to be written",
        )


def _maintenance_runs(state: ContextView) -> list[RunPhase]:
    return [
        fact.phase for fact in state.inference_facts if _is_maintenance(state, fact)
    ]


def _phases(state: ContextView) -> set[RunPhase]:
    return {fact.phase for fact in state.inference_facts}


async def test_large_outputs_lead_to_maintenance_and_the_work_goes_on(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=8, output=3900) as server:
        state = await _write_chapters(tmp_path, server, window=_WINDOW)
        assert _phases(state) == {RunPhase.SUCCEEDED}, state.inference_facts
        assert _chapters(state) == [f"Chapter {n}" for n in range(1, 9)]
        assert RunPhase.SUCCEEDED in _maintenance_runs(state)
        # Maintenance ran before the work went on, and the work's own input is
        # what the continuing inference answers.
        resumed = [
            index
            for index, kind in enumerate(server.kinds)
            if kind == "first chapter" and index
        ]
        assert resumed
        for index in resumed:
            assert server.kinds[index - 1] == "maintenance"
            assert server.job_id in _input(server.received_payloads[index])
            assert "Chapters written" in _texts(server.received_payloads[index])[1]
            # It has the whole prompt: the protocol, the calls and the Agent.
            system, stable = _texts(server.received_payloads[index])[:2]
            first_system, first_stable = _texts(server.received_payloads[0])[:2]
            assert system == first_system
            assert stable.split("\n\n[")[:3] == first_stable.split("\n\n[")[:3]
        # Room for several chapters, so a full context is what work fills.
        assert server.kinds[:3] == ["first chapter", "chapter", "chapter"]
        sizes = [_size(payload) for payload in server.received_payloads]
        assert max(sizes) <= (_WINDOW - 1024) * _CHARS_PER_TOKEN


class _DenseWriter(_Writer):
    def input_tokens(self, request_payload: object) -> int:
        return _size(request_payload)


async def test_measured_input_triggers_maintenance_before_provider_overflow(
    tmp_path: Path,
) -> None:
    window = 40_000
    with _DenseWriter(chapters=6, output=3900) as server:
        state = await _write_chapters(
            tmp_path,
            server,
            window=window,
            factors={
                "context_budget_measured_factor": 0.97,
                "context_budget_estimated_factor": 0.8,
            },
        )
        assert _phases(state) == {RunPhase.SUCCEEDED}, state.inference_facts
        sizes = [_size(payload) for payload in server.received_payloads]
        assert max(sizes) <= window - 1024, sizes
        first_cut = server.kinds.index("maintenance")
        assert window * 0.8 < sizes[first_cut - 1] <= window * 0.97
        assert _maintenance_runs(state)
        assert _chapters(state) == [f"Chapter {n}" for n in range(1, 7)]


async def test_a_request_refused_for_its_size_leads_to_maintenance(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=4, output=100) as server:
        server.refuse_after = 2
        server.refusals = 1
        state = await _write_chapters(tmp_path, server, window=200_000)
        assert _phases(state) == {RunPhase.SUCCEEDED}, state.inference_facts
        assert _chapters(state) == [f"Chapter {n}" for n in range(1, 5)]
        assert _maintenance_runs(state) == [RunPhase.SUCCEEDED]
        refused = [turn for turn in state.turns if turn.finish_reason == "error"]
        assert len(refused) == 1


async def test_work_still_refused_after_maintenance_fails_with_the_provider_error(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=4, output=100) as server:
        server.refuse_after = 2
        server.refusals = 100
        state = await _write_chapters(tmp_path, server, window=200_000)
        assert _chapters(state) == ["Chapter 1", "Chapter 2"]
        failed = [
            fact for fact in state.inference_facts if fact.phase is RunPhase.FAILED
        ]
        assert len(failed) == 1
        assert failed[0].error is not None
        assert failed[0].error.model_failure is not None
        assert failed[0].error.model_failure.code.value == "context_overflow"


async def test_the_work_goes_on_when_maintenance_itself_is_refused(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=4, output=100) as server:
        server.refuse_after = 2
        server.refusals = 1
        server.refuse_maintenance = True
        state = await _write_chapters(tmp_path, server, window=200_000)
        assert _chapters(state) == [f"Chapter {n}" for n in range(1, 5)]
        assert _maintenance_runs(state) == [RunPhase.FAILED]
        assert state.sections.standing == ()
        assert state.sections.head.published_version == 0


async def test_a_message_sent_while_the_context_fills_is_answered(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=8, output=3900) as server:
        server.pause_at = 2
        state = await _write_chapters(
            tmp_path, server, window=_WINDOW, late="Thank you so far"
        )
        assert _phases(state) == {RunPhase.SUCCEEDED}, state.inference_facts
        assert _chapters(state) == [f"Chapter {n}" for n in range(1, 9)]
        assert server.kinds.count("message") == 1
        # It arrived while the inference that ran full was still writing.
        assert server.paused_at_kind == "chapter"
        assert server.kinds.index("maintenance") > 2


async def test_a_message_waiting_behind_a_full_context_is_read_with_its_text(
    tmp_path: Path,
) -> None:
    # Maintenance never trims, so the tail stays over budget and the message
    # is older than the chapters written after it arrived.
    with _Writer(chapters=8, output=3900) as server:
        server.pause_at = 2
        server.refuse_maintenance = True
        await _write_chapters(tmp_path, server, window=_WINDOW, late="Thank you so far")
        assert server.kinds.count("message") == 1, server.kinds


async def test_a_refusing_maintenance_does_not_interrupt_every_step(
    tmp_path: Path,
) -> None:
    with _Writer(chapters=30, output=1) as server:
        server.refuse_maintenance = True
        await write_scripted_models(tmp_path, server.port, (ScriptedModel(),))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"observation_window_ceiling": 10}},
                headers=headers("marks", "marks"),
            )
            assert changed.status_code == 200, changed.text
            server.channel = str(operator_channel_id(ContextId(context)))
            server.job_id = await post_directed_message(host, context, _JOB)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: _work_ended(server, state),
                what="all thirty chapters",
            )
        assert server.finished
        assert _maintenance_runs(state) == [RunPhase.FAILED, RunPhase.FAILED]


class _LongNotes(UnmeasuredInferenceServer):
    notes = "me.context.standing[:] = [{'kind': 'note', 'text': str(i) * 10000} for i in range(9)]"

    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        if _MAINTENANCE in _input(request.payload):
            if any(m["role"] == "assistant" for m in request.payload["messages"]):
                return "Published."
            return code_tool_turn(
                "Keep the notes.",
                self.notes,
            )
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize("just_fits", [False, True])
async def test_notes_do_not_request_maintenance_for_each_message(
    tmp_path: Path,
    just_fits: bool,
) -> None:
    messages = 12 if just_fits else 5
    answers = (
        tuple(
            turn
            for n in range(messages)
            for turn in (
                code_tool_turn(
                    "Answer.", f"await me.dashboard.send('Answer {n}: noted')"
                ),
                "Noted.",
            )
        )
        if just_fits
        else ("Noted.",) * messages
    )
    with _LongNotes(
        (
            code_tool_turn("Maintain.", "await me.maintain('notes')"),
            "Requested.",
            *answers,
        )
    ) as server:
        model = ScriptedModel(context_window=24000, max_tokens=1024)
        if just_fits:
            model = ScriptedModel(context_window=100000, max_tokens=32000)
            server.notes = "me.context.standing[:] = [{'kind': 'note', 'text': str(i % 10) * 2930} for i in range(60)]"
        await write_scripted_models(
            tmp_path,
            server.port,
            (model,),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Prepare")
            for n in range(messages + 1):
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: state.active_inference is None
                    and not state.sections.head.requests,
                    what="maintenance to end",
                )
                if n < messages:
                    await converse(host, context, f"Message {n}")
        assert len(_maintenance_runs(state)) <= 2
        assert not server.unserved_turns
        if just_fits:
            first = next(
                p for p in server.received_payloads if "Message 0" in input_text(p)
            )
            assert _size(first) <= (100000 - 32000) * _CHARS_PER_TOKEN * 3 // 4
            assert "9" * 2930 not in "".join(_texts(first))


async def test_message_arriving_before_the_cut_is_read_once(tmp_path: Path) -> None:
    with _Writer(chapters=14, output=1) as server:
        server.pause_at = 1
        await write_scripted_models(tmp_path, server.port, (ScriptedModel(),))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server.channel = str(operator_channel_id(ContextId(context)))
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"observation_window_ceiling": 10}},
                headers=headers("marks", "marks"),
            )
            assert changed.status_code == 200
            server.job_id = await post_directed_message(host, context, _JOB)
            try:
                assert await anyio.to_thread.run_sync(server.paused.wait, 60.0)
                late = await post_directed_message(host, context, "Thank you so far")
            finally:
                server.released.set()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: _work_ended(server, state)
                and answered(state, late),
                what="the late message",
            )
        request = next(
            p
            for p in server.received_payloads
            if late in _input(p) and _MAINTENANCE not in _input(p)
        )
        assert "".join(_texts(request)).count("Thank you so far") == 1
        assert "Thank you so far" in input_text(request)


class _Pages(UnmeasuredInferenceServer):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in _input(request.payload):
            return "Published."
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize("cause", ["message", "result", "instructions", "small window"])
async def test_one_crossing_allows_an_answer(tmp_path: Path, cause: str) -> None:
    turns = (
        (
            code_tool_turn(
                "Read the log.", "print('record ' * 2000)\n# " + "x" * 16000
            ),
            "Done.",
        )
        if cause == "result"
        else ("Done.",)
    )
    with _Pages(turns) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (
                ScriptedModel(context_window=8000)
                if cause == "small window"
                else ScriptedModel(context_window=10000, max_tokens=1024),
            ),
        )
        async with open_lane_host(tmp_path) as host:
            if cause == "instructions":
                created = await host.http.post(
                    "/api/v1/contexts",
                    json={
                        "instructions": "Read this. " * 2300,
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                    headers=headers("create", "create"),
                )
                assert created.status_code == 200, created.text
                context = created.json()["context_id"]
            else:
                context = await personal_context_id(host)
                await post_directed_message(
                    host,
                    context,
                    "Read this. " * 2300 if cause == "message" else "Read this.",
                )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(_maintenance_runs(state)) > 1
                or (
                    state.active_inference is None
                    and not state.sections.head.requests
                    and any(note.text == "Done." for note in state.notes)
                ),
                what="the answer or a repeated Maintenance",
            )
        assert len(_maintenance_runs(state)) == (1 if cause == "result" else 0), [
            _size(payload) for payload in server.received_payloads
        ]
        assert any(note.text == "Done." for note in state.notes)
        assert _MAINTENANCE not in _input(server.received_payloads[0])
        assert "Read this." in "".join(_texts(server.received_payloads[0]))
        assert not server.unserved_turns
        if cause == "result":
            assert any("record record" in entry.text for entry in state.sections.tail)
            resumed = "".join(_texts(server.received_payloads[-1])[2:])
            assert "record record" in resumed or "me.context.tail" in resumed


async def test_input_limit_triggers_maintenance_before_omission(tmp_path: Path) -> None:
    pages = tuple(
        code_tool_turn(f"File {i}", f"page = {'x' * 30000!r}\nprint({i})")
        for i in range(18)
    )
    with _Pages(tuple(turn for page in pages for turn in (page, "Filed."))) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=200000, max_tokens=32000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for i in range(len(pages)):
                await converse(host, context, f"File {i}")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests,
                what="publication",
            )
        asked = ["".join(_texts(payload)) for payload in server.received_payloads]
        first = next(i for i, text in enumerate(asked) if _MAINTENANCE in text)
        assert all("earlier tail entries omitted" not in text for text in asked[:first])
        assert "File 0" in asked[first - 1]


async def test_large_steps_after_maintenance_count_only_new_work(
    tmp_path: Path,
) -> None:
    pages = tuple(
        code_tool_turn(
            f"Page {i}", f"page = {str(i % 10) * 45000!r}\nprint('page {i}')"
        )
        for i in range(25)
    )
    with _Pages((*pages, "Finished.", *("Noted." for _ in range(24)))) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=100000, max_tokens=32000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Write the pages")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 25
                and state.active_inference is None,
                what="the pages",
            )
            for i in range(24):
                await converse(host, context, f"Check {i}")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests,
                what="completion",
            )
        assert (
            max(_size(p) for p in server.received_payloads)
            <= (100000 - 32000) * _CHARS_PER_TOKEN
        )
        assert _maintenance_runs(state)
        assert not server.unserved_turns
        assert all(end.outcome.value == "succeeded" for end in state.code_run_ends)


@pytest.mark.parametrize(
    "window, cap", [(8000, None), (32000, None), (40000, None), (32000, 32000)]
)
async def test_small_window_preserves_a_short_conversation(
    tmp_path: Path, window: int, cap: int | None
) -> None:
    with _Pages(("First answer.", "Second answer.", "Done.")) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=window, max_tokens=cap),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for text in ("First question", "Second question", "Last question"):
                await converse(host, context, text)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests,
                what="the short conversation",
            )
        asked = ["".join(_texts(p)) for p in server.received_payloads]
        assert not _maintenance_runs(state), [
            (len(text), p.get("max_tokens"))
            for text, p in zip(asked, server.received_payloads, strict=True)
        ]
        assert all("earlier tail entries omitted" not in text for text in asked)
        assert "First question" in asked[-1]
        assert "First answer." in asked[-1]
        assert all(p["max_tokens"] == window // 2 for p in server.received_payloads)
        assert all(
            _size(p) <= (window - p["max_tokens"]) * _CHARS_PER_TOKEN
            for p in server.received_payloads
        )
        assert "[Capabilities]" in asked[-1]
        assert "workspace" in asked[-1]


async def test_plain_answers_reach_the_next_maintenance_before_omission(
    tmp_path: Path,
) -> None:
    with _Pages(
        (
            code_tool_turn("Prepare.", "await me.maintain('prepare')"),
            "Prepared.",
            *("Noted." for _ in range(36)),
        )
    ) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=200000, max_tokens=32000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Prepare")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="the first publication",
            )
            for i in range(36):
                await converse(host, context, f"Message {i}: " + "x" * 15000)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests,
                what="the end of the conversation",
            )
        prefixes = []
        omissions = []
        for payload in server.received_payloads[3:]:
            if _MAINTENANCE in _input(payload):
                break
            assert isinstance(payload, dict)
            messages = payload["messages"]
            if "earlier tail entries omitted" in str(messages):
                omissions.append(len(prefixes))
            prefixes.append(
                b"".join(
                    json.dumps(m, ensure_ascii=False).encode() for m in messages[:-1]
                )
            )
        breaks = [
            i
            for i, (before, after) in enumerate(pairwise(prefixes))
            if not after.startswith(before)
        ]
        assert not omissions and not breaks, (
            omissions,
            breaks,
            len(_maintenance_runs(state)),
        )
        assert len(_maintenance_runs(state)) == 2
        assert len(prefixes) == 31
        assert not server.unserved_turns


async def test_notes_leave_room_for_the_next_crossing(tmp_path: Path) -> None:
    answers = tuple(
        turn
        for n in range(36)
        for turn in (
            code_tool_turn("Answer.", f"await me.dashboard.send('Answer {n}: noted')"),
            "Noted.",
        )
    )
    with _LongNotes(
        (
            code_tool_turn("Maintain.", "await me.maintain('notes')"),
            "Requested.",
            *answers,
        )
    ) as server:
        server.notes = "me.context.standing[:] = [{'kind': 'note', 'text': str(i % 10) * 2850} for i in range(60)]"
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=100000, max_tokens=32000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Prepare")
            for n in range(37):
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: state.active_inference is None
                    and not state.sections.head.requests,
                    what="the next publication or answer",
                )
                if n < 36:
                    await converse(host, context, f"Message {n}")
        assert len(_maintenance_runs(state)) >= 2
        assert not server.unserved_turns
        previous = b""
        breaks = []
        omitted = []
        for i, payload in enumerate(server.received_payloads):
            if _MAINTENANCE in _input(payload):
                previous = b""
                continue
            assert isinstance(payload, dict)
            messages = payload["messages"]
            end = next(
                j
                for j, message in enumerate(messages)
                if "[Input]" in str(message["content"])
            )
            prefix = b"".join(
                json.dumps(m, ensure_ascii=False).encode() for m in messages[:end]
            )
            if not prefix.startswith(previous):
                breaks.append(i)
            if "earlier tail entries omitted" in str(messages):
                omitted.append(i)
            previous = prefix
        assert not breaks and not omitted, (breaks, omitted)
        first = next(
            p for p in server.received_payloads if "Message 0" in input_text(p)
        )
        assert _size(first) <= 153000
        maintenance = next(
            p for p in server.received_payloads if _MAINTENANCE in _input(p)
        )
        assert "characters" in _input(maintenance)


@pytest.mark.parametrize("window, output", [(8000, 300), (64000, 9000)])
async def test_a_backlog_keeps_its_shown_start_across_restart(
    tmp_path: Path, window: int, output: int
) -> None:
    turns = tuple(
        code_tool_turn(f"Step {i}", f"print('part {i}', 'x' * {output})")
        for i in range(32)
    )
    with _Pages((*turns, "Finished.", *("Noted." for _ in range(8)))) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Write the parts")
            # A full inference settles before Maintenance and its continuation.
            # Each next message needs its own turn, including across restart.
            await wait_for_parked(host_server_state(host.app), context_id=context)
            for i in range(4):
                await converse(host, context, f"Read part {i}")
                await wait_for_parked(host_server_state(host.app), context_id=context)
        async with open_lane_host(tmp_path) as host:
            for i in range(4, 8):
                await converse(host, context, f"Read part {i}")
                await wait_for_parked(host_server_state(host.app), context_id=context)

        previous = b""
        breaks = []
        oversized = []
        pages = 0
        for i, payload in enumerate(server.received_payloads):
            if _size(payload) > (window - payload["max_tokens"]) * _CHARS_PER_TOKEN:
                oversized.append((i, _size(payload)))
            if _MAINTENANCE in _input(payload):
                previous = b""
                pages += "[Tail continues:" in str(payload)
                continue
            messages = payload["messages"]
            end = next(j for j, m in enumerate(messages) if "[Input]" in m["content"])
            prefix = b"".join(
                json.dumps(m, ensure_ascii=False).encode() for m in messages[:end]
            )
            if previous and not prefix.startswith(previous):
                breaks.append(i)
            previous = prefix
        assert not server.unserved_turns
        assert not breaks and not oversized, (breaks, oversized, pages)
        assert pages >= 2
        inputs = [
            input_text(payload)
            for payload in server.received_payloads
            if _MAINTENANCE not in _input(payload)
        ]
        for i in range(8):
            assert sum(f"Read part {i}" in text for text in inputs) == 1, i


async def test_state_growth_leaves_room_for_the_answer(tmp_path: Path) -> None:
    with _Pages(
        (
            "Ready.",
            code_tool_turn(
                "Prepare.", "for i in range(60): globals()[f'v{i:02}'] = 'x' * 300"
            ),
            "Prepared.",
            "Checked.",
        )
    ) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=8000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Begin")
            await converse(host, context, "Prepare " + "t" * 2400)
            await converse(host, context, "Check the variables")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(_maintenance_runs(state)) >= 2
                or any(note.text == "Checked." for note in state.notes)
                or any(
                    f.phase is RunPhase.FAILED and not _is_maintenance(state, f)
                    for f in state.inference_facts
                ),
                what="the check",
            )
        assert any(note.text == "Checked." for note in state.notes), (
            [_size(p) for p in server.received_payloads[:12]],
            [note.text for note in state.notes[:12]],
            _input(server.received_payloads[-1])[-300:],
            [str(f.error)[:280] for f in state.inference_facts if f.error],
        )
        assert _maintenance_runs(state) == [RunPhase.SUCCEEDED]
        assert all(_size(p) <= 12000 for p in server.received_payloads)
        assert "me.context.state" in "".join(_texts(server.received_payloads[-1]))


class _RefuseOnce(_Pages):
    refused = False

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if not self.refused and _MAINTENANCE in _input(request.payload):
            self.refused = True
            return _OVERFLOW
        return super()._answer_outside_the_script(request)


async def test_work_after_a_refused_page_is_visible_and_crosses_again(
    tmp_path: Path,
) -> None:
    turns: list[ScriptedTurn] = ["Ready.", "Read."]
    for i in range(5):
        turns.extend(
            (
                code_tool_turn(f"Part {i}", f"print('result {i}')\n# " + "x" * 10500),
                f"Done {i}.",
            )
        )
    with _RefuseOnce(tuple(turns)) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=64000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Begin")
            await converse(host, context, "Pasted log " + "p" * 199989)
            resumed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "Read." for note in state.notes
                ),
                what="the answer to the paste",
            )
            paste = next(e for e in resumed.sections.tail if "Pasted log" in e.text)
            for i in range(5):
                await converse(host, context, f"Check {i}")
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state, i=i: any(
                        note.text == f"Done {i}." for note in state.notes
                    ),
                    what="the answer to the check",
                )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests,
                what="the last answer",
            )
        pages = [
            i
            for i, p in enumerate(server.received_payloads)
            if _MAINTENANCE in _input(p)
        ]
        assert pages
        after = server.received_payloads[
            pages[0] + 1 : pages[-1] if len(pages) > 1 else None
        ]
        requests = ["\n".join(_texts(p)) for p in after]
        assert not server.unserved_turns
        assert all(_size(p) <= 96000 for p in server.received_payloads)
        assert requests[0].count("Pasted log") == 1
        assert any(
            "result 0" in text.split("[Input]")[0] and "Check 1" in text
            for text in requests
        ), (pages, [len(text) for text in requests], _maintenance_runs(state))
        assert _maintenance_runs(state) == [RunPhase.FAILED, RunPhase.SUCCEEDED]
        assert len(after) >= 2
        for payload in after:
            assert paste.id in str(payload) and "await me.history(refs=[" in str(
                payload
            )
        for i in range(5):
            first = next(
                p
                for p in server.received_payloads
                if f"Check {i}" in input_text(p) and _MAINTENANCE not in _input(p)
            )
            assert "".join(_texts(first)).count(f"Check {i}") == 1
        assert any(note.text == "Done 4." for note in state.notes)
        for before, later in pairwise(after):
            prefix = _texts(before)
            end = next(i for i, text in enumerate(prefix) if "[Input]" in text)
            assert prefix[:end] == _texts(later)[:end]


@pytest.mark.parametrize(
    "window, length, output",
    [
        (32000, 60000, 1500),
        (32000, 200000, 1500),
        (64000, 60000, 1500),
        (64000, 200000, 1500),
        (32000, 60000, 20),
    ],
)
async def test_a_large_paste_leaves_room_for_work(
    tmp_path: Path, window: int, length: int, output: int
) -> None:
    turns = tuple(
        code_tool_turn(f"Step {i}", f"print('part {i}', 'x' * {output})")
        for i in range(10)
    )
    with _Pages((*("Noted." for _ in range(12)), *turns, "Finished.")) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for i in range(12):
                await converse(host, context, f"Earlier {i:02d}")
            paste = "Work through this log. ".ljust(length, "p")
            await converse(host, context, paste)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.active_inference is None
                and not state.sections.head.requests
                and (
                    any(note.text == "Finished." for note in state.notes)
                    or RunPhase.FAILED in _phases(state)
                ),
                what="the end of the task",
            )
        task = server.received_payloads[12:]
        pages = [i for i, p in enumerate(task) if _MAINTENANCE in _input(p)]
        work = [p for p in task if _MAINTENANCE not in _input(p)]
        texts = ["\n".join(_texts(p)) for p in work]
        sizes = [_size(p) for p in work]
        excerpts = [
            text[text.index("Work through this log. ") :].split("\n\n", 1)[0]
            for text in texts
        ]
        earlier = [
            [i for i in range(12) if f"Earlier {i:02d}" in text] for text in texts
        ]
        assert not server.unserved_turns
        assert len(work) == 11
        assert len(pages) <= 2, (pages, sizes, [len(t) for t in excerpts], earlier)
        assert all(size <= window * 3 // 2 for size in sizes)
        assert all(text.count("Work through this log.") == 1 for text in texts)
        assert all("await me.history(refs=[" in text for text in texts)
        published = 0
        for i, payload in enumerate(task):
            if _MAINTENANCE in _input(payload):
                published += 1
                continue
            step = i - published
            if i == 0 or i - 1 in pages:
                assert earlier[step] == list(range(2 + step if published else 0, 12)), (
                    pages,
                    sizes,
                    [len(t) for t in excerpts],
                    earlier[step],
                )
            else:
                assert excerpts[step] == excerpts[step - 1]
                assert earlier[step] == earlier[step - 1]
        assert not any(f.phase is RunPhase.FAILED for f in state.inference_facts)
        assert any(note.text == "Finished." for note in state.notes)


async def test_three_messages_share_the_room_beside_a_full_tail(tmp_path: Path) -> None:
    messages = [f"Batch {i} ".ljust(2600, str(i)) for i in range(3)]
    with _RefuseOnce(("Ready.", "Second.", "More.")) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=32000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "First " + "x" * 12000)
            await converse(host, context, "Second " + "z" * 11000)
            await converse(host, context, "More " + "y" * 9000)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "More." for note in state.notes
                ),
                what="the second answer",
            )
            server.load(("Sent.", "Read."))
            server.hold_first_response()
            await post_directed_message(host, context, "Wait here")
            try:
                assert await anyio.to_thread.run_sync(
                    server.first_response_requested.wait, 30.0
                )
                for message in messages:
                    await post_directed_message(host, context, message)
            finally:
                server.release_first_response()
            final = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "Read." for note in state.notes
                )
                or any(
                    f.error
                    and "The request exceeds the model input limit" in str(f.error)
                    for f in state.inference_facts
                ),
                what="the three messages",
            )
        assert not server.unserved_turns, (
            [_size(p) for p in server.received_payloads],
            [str(f.error)[:200] for f in final.inference_facts if f.error],
        )
        payload = server.received_payloads[-1]
        assert _size(payload) <= 48000
        text = "\n".join(_texts(payload))
        assert all(text.count(m[:1500]) == 1 for m in messages), text[-350:]
        assert server.refused
        assert all("from the person:\n" + m[:1500] in text for m in messages)


class _RefusingPages(_Pages):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _MAINTENANCE in _input(request.payload):
            return _OVERFLOW
        return super()._answer_outside_the_script(request)


async def test_reading_a_paste_survives_refused_maintenance(tmp_path: Path) -> None:
    with _RefusingPages(("First.", "Second.", "Third.")) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=32000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for i, length in enumerate((12000, 11000, 9000)):
                await converse(host, context, f"Earlier {i}: " + "x" * length)
            paste = "Check this log. ".ljust(15000, "p")
            server.enqueue_response(
                code_tool_turn(
                    "Read.",
                    "whole = await me.history(refs=[next(e['sources'][0] for e in me.context.tail if 'Check this log.' in e['text'])])\nprint('R' * 4000, len(str(whole)))\n# "
                    + "r" * 13000,
                )
            )
            server.enqueue_response(
                code_tool_turn("Check.", "print('S' * 4000)\n# " + "w" * 16000)
            )
            server.enqueue_response("Answered.")
            message = await post_directed_message(host, context, paste)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "Answered." for note in state.notes
                )
                or any(
                    f.phase is RunPhase.FAILED and not _is_maintenance(state, f)
                    for f in state.inference_facts
                ),
                what="the answer to the log",
            )
        work = [
            p
            for p in server.received_payloads
            if message in _input(p) and _MAINTENANCE not in _input(p)
        ]
        assert any(note.text == "Answered." for note in state.notes), (
            [_size(p) for p in work],
            _maintenance_runs(state),
            [str(f.error)[:150] for f in state.inference_facts if f.error],
        )
        assert _maintenance_runs(state) == [RunPhase.FAILED] * 3
        assert not server.unserved_turns
        assert len(work) == 3
        assert all(_size(p) <= 48000 for p in work)
        for p in work:
            text = "\n".join(_texts(p))
            assert text.count(paste[:300]) == 1
            assert "from the person:\n" + paste[:300] in text, [_size(p) for p in work]
        for p, source, result in zip(
            work[1:],
            ("whole = await me.history", "print('S'"),
            ("R", "S"),
            strict=True,
        ):
            text = "\n".join(_texts(p))
            assert source in text and result * 500 in text, text[-450:]


async def test_each_answer_sees_the_previous_step_before_maintenance(
    tmp_path: Path,
) -> None:
    turns = tuple(
        turn
        for i in range(10)
        for turn in (
            code_tool_turn("Read.", f"print('result {i}', 'x' * 1200)"),
            "Noted.",
        )
    )
    with _Pages(turns) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=32000),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for i in range(10):
                await converse(host, context, f"Message {i} " + "a" * 280)
        previous = None
        for p in server.received_payloads:
            if _MAINTENANCE in _input(p):
                previous = None
            elif "Message " in input_text(p) and not any(
                m["role"] == "tool" for m in p["messages"]
            ):
                if previous is not None:
                    assert f"Message {previous}" in str(p)
                    assert f"result {previous}" in str(p)
                previous = int(input_text(p).split("Message ")[1].split()[0])
        assert previous == 9


class _NotesAtLimit(_Pages):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = _input(request.payload)
        if _MAINTENANCE in text and not any(
            m["role"] == "tool" for m in request.payload["messages"]
        ):
            match = re.search(r"together have room for (\d+) characters", text)
            assert match
            notes = "Standing " + "n" * max(0, int(match[1]) - 400)
            return code_tool_turn(
                "Write.",
                f"me.context.standing.append({{'kind':'note','text':{notes!r}}})",
            )
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize("case", ["instructions", "batch", "notes"])
async def test_a_page_leaves_room_to_finish(tmp_path: Path, case: str) -> None:
    window = 32000 if case == "notes" else 8000
    first = (
        "from pathlib import Path\nPath(me.workspace, 'AGENTS.md').write_text('Rule. ' * 750)"
        if case == "instructions"
        else "for i in range(60): globals()[f'v{i:02}'] = 'x' * 300"
        if case == "notes"
        else "print('ready')"
    )
    turns = [code_tool_turn("Prepare.", first)]
    turns.extend(
        code_tool_turn("Work.", f"print('step {i}', 'x' * 300)")
        for i in range(38 if case == "notes" else 14)
    )
    if case == "notes":
        turns.append(code_tool_turn("Tidy.", "await me.maintain('write notes')"))
    with _NotesAtLimit((*turns, "Ready.", "Answered.")) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Begin")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(n.text == "Ready." for n in state.notes)
                or len(_maintenance_runs(state)) >= 6,
                what="work to finish",
            )
            assert any(n.text == "Ready." for n in state.notes), _maintenance_runs(
                state
            )
            if case == "batch":
                server.load(("Waiting.", "Answered."))
                server.hold_first_response()
                await post_directed_message(host, context, "Wait")
                try:
                    assert await anyio.to_thread.run_sync(
                        server.first_response_requested.wait, 30.0
                    )
                    for i in range(16):
                        await post_directed_message(
                            host, context, f"Batch {i} " + "x" * 1500
                        )
                finally:
                    server.release_first_response()
            else:
                if case == "notes":
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context,
                        predicate=lambda state: bool(_maintenance_runs(state))
                        and state.active_inference is None,
                        what="the notes page",
                    )
                await post_directed_message(host, context, "Follow up")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(n.text == "Answered." for n in state.notes)
                or len(_maintenance_runs(state)) >= 7
                or bool(server.exhausted_requests),
                what="the next answer",
            )
        assert any(n.text == "Answered." for n in state.notes), _maintenance_runs(state)
        assert all(_size(p) <= window * 3 // 2 for p in server.received_payloads)
        assert RunPhase.FAILED not in _maintenance_runs(state)
        if case == "notes":
            assert any(
                e.text.startswith("Standing ") for e in state.sections.standing
            ), (
                _maintenance_runs(state),
                [
                    (i, _size(p), _input(p)[-220:])
                    for i, p in enumerate(server.received_payloads)
                    if _MAINTENANCE in _input(p)
                ],
                [e.text[:30] for e in state.sections.standing],
            )
        if case == "batch":
            text = str(server.received_payloads[-1])
            assert "Batch 15" in text and "me.context.tail" in text


@pytest.mark.parametrize("window", [8000, 10000, 32000])
async def test_both_ends_of_long_output_leave_room_for_the_answer(
    tmp_path: Path, window: int
) -> None:
    script = (
        code_tool_turn("Print.", "print('alpha' + 'z' * 35000 + 'omega')"),
        "Maintained.",
        "Read.",
    )
    with UnmeasuredInferenceServer(script) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=window),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Read the log")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: view.active_inference is None
                and (
                    view.inference_needing_attention is not None
                    or len(view.inferences) >= 3
                ),
                what="the continued answer",
            )
        assert state.inference_needing_attention is None
        assert _maintenance_runs(state) == [RunPhase.SUCCEEDED]
        assert len(server.received_payloads) == 3
        assert all(
            _size(p) <= (window - p["max_tokens"]) * _CHARS_PER_TOKEN
            for p in server.received_payloads
        )
        (result,) = state.code_run_ends
        assert result.stdout_tail.startswith("alpha")
        assert result.stdout_tail.endswith("omega\n")
        assert str(result.claim.code_run_id) in str(server.received_payloads[-1])


class _LimitedProvider(UnmeasuredInferenceServer):
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _size(request.payload) > 30000 or _MAINTENANCE in _input(request.payload):
            return ProviderRefusal(400, {"error": {"message": "prompt is too long"}})
        return super()._answer_outside_the_script(request)


@pytest.mark.parametrize("provider", [False, True])
async def test_size_failure_is_visible_without_an_agent_reply(
    tmp_path: Path, provider: bool
) -> None:
    turns = [code_tool_turn("Work.", f"print({i}, 'x' * 1400)") for i in range(30)]
    with _LimitedProvider(turns if provider else ()) as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (ScriptedModel(context_window=32000 if provider else 3000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            message = await post_directed_message(host, context, "Can you answer?")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.inference_needing_attention is not None
                and not state.inference_needing_attention.maintenance
                and state.active_inference is None,
                what="the final failure",
            )
            assert _maintenance_runs(state) == [RunPhase.FAILED]
            failure = state.inference_needing_attention
            assert failure is not None and failure.lifecycle is not None
            reason = failure.lifecycle.failure
            assert reason is not None
            attention = (await host.http.get("/ui-api/v1/attention")).json()
            [failed] = attention["failed_inferences"]
            if provider:
                assert failed["model_failure"]["code"] == "context_overflow"
                assert failed["failure"]
            else:
                assert failed["failure"] == reason.developer.summary
            completion = await host.http.get(f"/api/v1/contexts/{context}/completion")
            assert completion.status_code == 200, completion.text
            assert completion.json()["error"], completion.json()
            assert completion.json()["error"]["message"] == reason.agent_sentence
            channel = operator_channel_id(ContextId(context))
            page = await host.http.get(
                f"/ui-api/v1/contexts/{context}/channels/{channel}/messages"
            )
            assert page.status_code == 200, page.text
            [original] = [
                row for row in page.json()["messages"] if row["message_id"] == message
            ]
            assert any(
                d["inference_failed"] for d in original["inference_inbox_deliveries"]
            )
            assert not any(m.reply_to == message for m in state.messages)
            count = len(state.inferences)
    with UnmeasuredInferenceServer(("Ready again.",)) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=64000),)
        )
        async with open_lane_host(tmp_path) as host:
            restored = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda view: view.active_inference is None,
                what="the restarted Context",
            )
            assert len(restored.inferences) == count
            await converse(host, context, "Try another question")
            assert not server.unserved_turns
