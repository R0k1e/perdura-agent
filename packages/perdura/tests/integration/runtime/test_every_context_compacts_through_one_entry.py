"""Every context compacts through one entry.

The context budget requests Maintenance, which publishes the retained suffix; a provider that refuses a prompt for its size asks for the
same Maintenance. Maintenance is the one place that rewrites the context.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    code_tool_turn,
    scripted_inference,
    write_scripted_models,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.context_sections import BUDGET_REASON_PREFIX
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_MAINTENANCE_MARKER = "This inference is Maintenance"
# One page is one code entry of the tail: the code assigns this many characters.
_PAGE_CHARACTERS = 8_000
_PAGES = 8
# The smallest budget factor and characters per token the Host applies to a window.
_BUDGET_FACTOR = 0.92
_CHARACTERS_PER_TOKEN = 3


def _page_marker(index: int) -> str:
    return f"page-{index}-"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The page program only assigns one string literal.",
)
def _page_code(index: int) -> str:
    marker = _page_marker(index)
    filler = "x" * (_PAGE_CHARACTERS - len(marker))
    return f"page = {marker + filler!r}\nNone"


def _pages_script(pages: int) -> tuple[ScriptedTurn, ...]:
    return tuple(
        turn
        for index in range(pages)
        for turn in (
            code_tool_turn(f"Keep page {index}.", _page_code(index)),
            f"Page {index} kept.",
        )
    )


def _text(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False)


class _BudgetInference(QueuedInferenceServer):
    """Answers Maintenance with no edit and refuses one prompt for its size."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.refuse_once_with: str | None = None
        self.refused: list[int] = []

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = _text(request.payload)
        if _MAINTENANCE_MARKER in text:
            # The Context stays as it is: only the request is observed here.
            return "Nothing to change."
        if (
            self.refuse_once_with is not None
            and not self.refused
            and self.refuse_once_with in text
        ):
            self.refused.append(len(self.received_payloads) - 1)
            return ProviderRefusal(
                status=400,
                body={
                    "error": {
                        "message": "This model's maximum context length is exceeded.",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
        return super()._answer_outside_the_script(request)


def _maintenance_reasons(inference: QueuedInferenceServer) -> list[str]:
    return [
        text
        for payload in inference.received_payloads
        if _MAINTENANCE_MARKER in (text := _text(payload))
    ]


def _settled_pages(state: ContextView, pages: int) -> bool:
    return (
        sum(item.outcome is CodeRunOutcome.SUCCEEDED for item in state.code_run_ends)
        == pages
        and not state.open_code_runs
        and not state.running_code
    )


async def _keep_pages(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    inference: _BudgetInference,
    *,
    pages: int,
    context_window: int | None,
) -> ContextView:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        root,
        inference.port,
        (ScriptedModel(context_window=context_window, max_tokens=1024),),
    )
    async with open_lane_host(root) as host:
        context = await personal_context_id(host)
        for index in range(pages):
            before = len(_maintenance_reasons(inference))
            message = await post_directed_message(host, context, f"Keep page {index}.")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state, message=message, before=before: answered(
                    state, message
                )
                or len(_maintenance_reasons(inference)) > before + 2,
                what=f"page {index} to settle",
            )
            assert answered(state, message), [
                len(text) for text in _maintenance_reasons(inference)
            ]
        return await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda state: _settled_pages(state, pages)
            or (
                any(
                    item.lifecycle is not None
                    and item.lifecycle.phase is InferencePhase.FAILED
                    for item in state.inferences
                )
                and state.active_inference is None
            ),
            what=f"{pages} kept pages",
        )


async def _first_prompt_characters(root: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    with _BudgetInference(_pages_script(1)) as inference:
        await _keep_pages(root, monkeypatch, inference, pages=1, context_window=None)
        return len(_text(inference.received_payloads[0]))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed programs only assign a string literal.",
)
@pytest.mark.anyio
async def test_budget_pressure_publishes_a_shorter_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "first").mkdir()
    (tmp_path / "run").mkdir()
    first = await _first_prompt_characters(tmp_path / "first", monkeypatch)
    # Room for the first prompt and about one and a half pages: eight pages
    # cannot all stay in the prompt.
    window = math.ceil(
        (first + _PAGE_CHARACTERS * 3 // 2) / (_BUDGET_FACTOR * _CHARACTERS_PER_TOKEN)
    )
    with _BudgetInference(_pages_script(_PAGES)) as inference:
        state = await _keep_pages(
            tmp_path / "run",
            monkeypatch,
            inference,
            pages=_PAGES,
            context_window=window,
        )
        payloads = [_text(payload) for payload in inference.received_payloads]
        reasons = _maintenance_reasons(inference)
        assert inference.exhausted_requests == 0

    last = next(text for text in reversed(payloads) if _MAINTENANCE_MARKER not in text)
    shape = [
        (
            _MAINTENANCE_MARKER in text,
            [index for index in range(_PAGES) if _page_marker(index) in text],
            "omitted to fit" in text,
            len(text),
        )
        for text in payloads
    ]
    assert reasons, shape
    assert _page_marker(0) not in last, shape
    assert any(_page_marker(index) in last for index in range(1, _PAGES)), shape
    assert not any(_page_marker(0) in entry.text for entry in state.sections.tail)
    assert any(BUDGET_REASON_PREFIX in text for text in reasons)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed programs only assign a string literal.",
)
@pytest.mark.anyio
async def test_a_provider_refusal_for_size_asks_for_maintenance_and_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _BudgetInference(_pages_script(2)) as inference:
        # The prompt that first carries the second request is refused as too long.
        inference.refuse_once_with = "Keep page 1."
        await _keep_pages(
            tmp_path, monkeypatch, inference, pages=2, context_window=None
        )
        payloads = [_text(payload) for payload in inference.received_payloads]
        reasons = _maintenance_reasons(inference)
        assert inference.exhausted_requests == 0

    assert inference.refused, payloads
    refused = inference.refused[0]
    assert any(
        f"{BUDGET_REASON_PREFIX}: the model provider refused the request for its size"
        in text
        for text in reasons
    ), reasons
    # After its Maintenance the same work is asked again and answered.
    assert any(
        "Keep page 1." in text and _MAINTENANCE_MARKER not in text
        for text in payloads[refused + 1 :]
    ), payloads


_HELD_FILE = "held-token.txt"
_HELD_SOURCE = (
    "import secrets\n"
    "from pathlib import Path\n"
    "held = secrets.token_hex(16)\n"
    f'Path(me.agentdir, "{_HELD_FILE}").write_text(held)\n'
    "def reveal():\n"
    "    return held\n"
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "Fixed programs bind a random value, curate context entries, and "
        "compare the value with the Context's own file."
    ),
)
@pytest.mark.anyio
async def test_native_maintenance_keeps_an_unprinted_value_in_current_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = "The held value remains available in the namespace."
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Bind the held value.", _HELD_SOURCE + "None"),
            code_tool_turn("Request Maintenance.", "await me.maintain('tidy')"),
            "Requested.",
            code_tool_turn(
                "Keep the relevant history.",
                "assert all(held not in entry['text'] for entry in me.context.tail)\n"
                "assert all(held not in entry['text'] for entry in me.context.history)\n"
                f"me.context.history.append({{'kind': 'history', 'text': {summary!r}}})\n"
                "me.context.tail[:] = []\nNone",
            ),
            "Maintained.",
            code_tool_turn(
                "Confirm the held value is unchanged.",
                f"reveal() == held == Path(me.agentdir, {_HELD_FILE!r}).read_text()",
            ),
            "Confirmed.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Bind a value and tidy the context")
            maintained = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    item.maintenance
                    and item.lifecycle is not None
                    and item.lifecycle.phase is not InferencePhase.QUEUED
                    for item in state.inferences
                ),
                what="Maintenance to publish its revision",
            )
            assert [
                item.lifecycle.phase
                for item in maintained.inferences
                if item.maintenance and item.lifecycle is not None
            ] == [InferencePhase.SUCCEEDED]
            sections = maintained.sections
            assert sections.head.maintenance is None
            assert sections.head.published_version > 0
            assert [entry.text for entry in sections.history] == [summary]
            raw = await read_test_contextdir_file(
                tmp_path, ContextId(context), _HELD_FILE
            )
            token = raw.decode("utf-8")
            assert len(token) == 32
            assert token not in _HELD_SOURCE

            first_maintenance = next(
                payload
                for payload in inference.received_payloads
                if "This inference is Maintenance" in json.dumps(payload)
            )
            assert isinstance(first_maintenance, dict)
            messages = first_maintenance["messages"]
            assert isinstance(messages, list)
            contents = [str(message["content"]) for message in messages]
            (volatile,) = [
                content for content in contents if "[Current state]\n" in content
            ]
            before_state, state_heading, after_state = volatile.partition(
                "[Current state]\n"
            )
            current, input_heading, current_input = after_state.partition("[Input]\n")
            assert state_heading and input_heading
            assert token in current
            assert token not in before_state
            assert token not in current_input
            assert all(
                token not in content for content in contents if content != volatile
            )
            assert all(
                token not in entry.text
                for entry in (*sections.standing, *sections.history, *sections.tail)
            )

            await converse(host, context, "Check the held value")
            checked = await view_context(
                host_server_state(host.app).services.runtime, ContextId(context)
            )
            latest = checked.code_run_ends[-1]
            assert latest.outcome is CodeRunOutcome.SUCCEEDED
            assert latest.value_excerpt == "True"
            sections = checked.sections
            assert [entry.text for entry in sections.history] == [summary]
            assert all(
                token not in entry.text
                for entry in (*sections.standing, *sections.history, *sections.tail)
            )
            assert inference.exhausted_requests == 0


_FORGET = code_tool_turn("Forget it.", "del me.context.tail[:]\nNone")


@pytest.mark.parametrize(
    "forgetting",
    [
        pytest.param(
            (
                code_tool_turn(
                    "Forget it.", "del me.context.tail[:]\nawait me.maintain('tidy')"
                ),
                "Asked.",
                "Tidied.",
            ),
            id="deferred-edit",
        ),
        pytest.param(
            (
                code_tool_turn("Ask.", "await me.maintain('tidy')"),
                "Asked.",
                _FORGET,
                "Tidied.",
            ),
            id="maintenance",
        ),
    ],
)
async def test_a_prompt_says_which_records_it_does_not_show_and_how_to_read_them(
    forgetting: tuple[ScriptedTurn, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Count the boxes.", "print('boxes', 6 * 7)"),
            "Counted.",
            *forgetting,
            code_tool_turn(
                "Look back.",
                "import re\n"
                "page = await me.history(limit=50)\n"
                "assert any('boxes 42' in str(item) for item in page['items'])\n"
                "own = me.get(re.search(\"context_id='(.+?)'\", repr(me))[1])\n"
                "(found,) = await own.search('ledger boxes', plane='messages')\n"
                "read = await me.history(refs=[found['message_id']])\n"
                "assert 'ledger boxes' in str(read['items'])\n"
                "assert await own.search('6 * 7', plane='code')\n"
                "assert await own.search('boxes 42', plane='results')\n"
                "print('all', 'read')",
            ),
            "Read.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Count the ledger boxes")
            assert "[Earlier records]" not in _text(inference.received_payloads[-1])
            await converse(host, context, "Forget what you did")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0,
                what="the tail edit to publish",
            )
            await converse(host, context, "What did you do first?")
    looked = _text(inference.received_payloads[-1])
    assert "all read" in looked, looked[looked.rindex("[Tail]") :][-5000:]
    asked = _text(inference.received_payloads[-2])
    assert "ledger boxes" not in asked
    assert "[Earlier records]" in asked
    assert ").search(words" in asked
