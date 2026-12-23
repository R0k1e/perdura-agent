"""Every context compacts through one entry.

A scripted model prints a large page per Step against a small context window.
The provider reports input tokens from the request's size, so the context
budget sees the prompt grow. Whenever the runtime asks for a Compression Step
the model answers it with a short summary, and a Maintenance Step with a Step
that changes nothing; everything else is the script.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
    write_scripted_models,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_GOAL = "Print the page snapshots one per Step, then return 'done'."
# The window for the tests that only need compaction to be reachable. The
# budget test below does not use it: that bound is measured from the first
# request, because a fixed total silently assumes how long the prompt is.
_CONTEXT_WINDOW = 16_000
# The provider counts one token per four characters of the JSON request.
_CHARACTERS_PER_TOKEN = 4
# Prints an 8,000-character page. Two of those pages are the growth a small
# window still compacts, and the request that crosses the budget can carry
# one page more than the last request that was under it.
_PAGE_CHARACTERS = 8_000


# Prints an 8,000-character page that differs on every Step, so each Step
# makes progress.
_PAGE_CODE = (
    "import time\n"
    "stamp = time.time_ns()\n"
    "page = ''.join(f'row {stamp}-{i}: price {i * 7 % 997} ' for i in range(2000))\n"
    "print(page[:8000])\n"
)
_SUMMARY_TEXT = "Snapshots printed so far; nothing else to keep."
_SUMMARY_CODE = f"compressed_code_history = '{_SUMMARY_TEXT}'"


def _page_turn(index: int) -> ScriptedTurn:
    return execute_python_turn(f"Snapshot {index}.", _PAGE_CODE)


def _window_above_baseline(baseline_tokens: int) -> int:
    """The model window for one measured first request.

    The room is the pages this script prints, counted the way the provider
    counts the request, not a fixed total. A longer prompt raises the first
    request and the window together.
    """

    page_tokens = _PAGE_CHARACTERS // _CHARACTERS_PER_TOKEN
    # Two pages still fit in a small window. The crossing request can hold
    # one further half page of turn framing around them.
    return baseline_tokens + page_tokens * 2 + page_tokens // 2


def _overflow_bounds(baseline_tokens: int) -> tuple[int, int]:
    """The size above which the provider refuses once, and a window that the
    script's own pages never fill, so only the refusal can start compaction."""

    page_tokens = _PAGE_CHARACTERS // _CHARACTERS_PER_TOKEN
    return (
        baseline_tokens + page_tokens * 2 + page_tokens // 2,
        baseline_tokens + page_tokens * 10,
    )


def _newest_message(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return ""
    return json.dumps(messages[-1])


def _asks_for_compression(payload: object) -> bool:
    """Whether this request's newest message is a compaction request."""

    return "source_step_range" in _newest_message(payload)


def _asks_for_maintenance(payload: object) -> bool:
    """Whether this request's newest message is a maintenance request."""

    return "run.maintenance_requested" in _newest_message(payload)


class _SummarizingInference(QueuedInferenceServer):
    """Answers every Compression Step with one short summary."""

    def __init__(self, responses: Sequence[ScriptedTurn]) -> None:
        super().__init__(responses, measures_request_size=True)
        self.compression_requests: list[int] = []
        self.overflow_refusals: list[int] = []
        self.refuse_once_above: int | None = None

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        index = len(self.received_payloads) - 1
        if _asks_for_compression(request.payload):
            self.compression_requests.append(index)
            # A Compression Step answers with the call alone.
            return ExecutePythonTurn(summary="", code=_SUMMARY_CODE)
        if _asks_for_maintenance(request.payload):
            # The maintenance cadence depends on the prompt's size; its Step
            # is not part of what this test scripts.
            return ExecutePythonTurn(summary="", code="pass")
        if (
            self.refuse_once_above is not None
            and not self.overflow_refusals
            and self.input_tokens(request.payload) > self.refuse_once_above
        ):
            self.overflow_refusals.append(index)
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


async def _narrow_observation_window(root: Path) -> None:
    """Keep so few turns in view that a short script has a prefix to compact."""

    await set_instance_settings(
        root, ("--observation-window", "2", "--observation-window-ceiling", "4")
    )


async def _run_to_return(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    inference: _SummarizingInference,
    *,
    key: str,
    context_window: int = _CONTEXT_WINDOW,
    narrow_observation_window: bool = False,
) -> dict[str, object]:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    if narrow_observation_window:
        await _narrow_observation_window(root)
    await write_scripted_models(
        root,
        inference.port,
        (ScriptedModel(context_window=context_window),),
    )
    async with open_lane_host(root) as host:
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions=_GOAL,
                spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        response = await wait_for_context_completion(host.sdk, SdkContextId(context_id))
        assert isinstance(response, Success), response
        return response.unwrap()


def _instance(tmp_path: Path) -> Path:
    root = tmp_path / "instance"
    root.mkdir(parents=True)
    return root


def _script(pages: int) -> tuple[ScriptedTurn, ...]:
    return (
        *(_page_turn(index) for index in range(pages)),
        execute_python_turn("Returning.", return_expression('"done"')),
    )


async def _measured_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """Tokens in the first request. The context window is not part of that request."""

    with _SummarizingInference(_script(0)) as inference:
        report = await _run_to_return(
            _instance(tmp_path / "baseline"),
            monkeypatch,
            inference,
            key="baseline",
        )
    assert report.status is RunOutcomeStatus.RETURNED, report
    assert inference.received_payloads
    return inference.input_tokens(inference.received_payloads[0])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs only build and print a string, assign a literal and return a literal.",
)
@pytest.mark.anyio
async def test_a_window_compacts_and_falls_back_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = await _measured_baseline(tmp_path, monkeypatch)
    window = _window_above_baseline(baseline)
    with _SummarizingInference(_script(10)) as inference:
        report = await _run_to_return(
            _instance(tmp_path / "run"),
            monkeypatch,
            inference,
            key="compacts",
            context_window=window,
        )
        sizes = [
            inference.input_tokens(payload) for payload in inference.received_payloads
        ]

    assert report.status is RunOutcomeStatus.RETURNED, report
    assert inference.exhausted_requests == 0
    assert sizes[0] == baseline, sizes
    assert inference.compression_requests, sizes
    first = inference.compression_requests[0]
    after = sizes[first + 1 :]
    assert after and max(after) <= window, (
        sizes,
        inference.compression_requests,
        window,
    )
    assert max(sizes) <= window * 1.2, (sizes, window)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs only build and print a string, assign a literal and return a literal.",
)
@pytest.mark.anyio
async def test_a_provider_overflow_shrinks_the_next_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = await _measured_baseline(tmp_path, monkeypatch)
    refuse_above, window = _overflow_bounds(baseline)
    with _SummarizingInference(_script(4)) as inference:
        # Refuse the first prompt that holds more than two printed pages as too
        # long, well before the runtime's own budget would cross.
        inference.refuse_once_above = refuse_above
        report = await _run_to_return(
            _instance(tmp_path / "run"),
            monkeypatch,
            inference,
            key="overflow-compacts",
            context_window=window,
            narrow_observation_window=True,
        )
        sizes = [
            inference.input_tokens(payload) for payload in inference.received_payloads
        ]

    assert report.status is RunOutcomeStatus.RETURNED, report
    assert inference.exhausted_requests == 0
    assert inference.overflow_refusals
    refused = inference.overflow_refusals[0]
    assert sizes[refused + 1] < sizes[refused], sizes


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
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
                    for item in state.code_runs.admissions
                ),
                what="Maintenance to publish its revision",
            )
            assert [
                item.lifecycle.phase
                for item in maintained.code_runs.admissions
                if item.maintenance and item.lifecycle is not None
            ] == [InferencePhase.SUCCEEDED]
            sections = maintained.context_sections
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
            (volatile,) = [content for content in contents if "[Tail]\n" in content]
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
            checked = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context)
            )
            latest = checked.code_runs.settled[-1]
            assert latest.outcome is CodeRunOutcome.SUCCEEDED
            assert latest.value_excerpt == "True"
            sections = checked.context_sections
            assert [entry.text for entry in sections.history] == [summary]
            assert all(
                token not in entry.text
                for entry in (*sections.standing, *sections.history, *sections.tail)
            )
            assert inference.exhausted_requests == 0
