"""Every context compacts through one entry, whatever its window.

A scripted model prints a large page per Step against a small context window.
The provider reports input tokens from the request's size, so the context
budget sees the prompt grow. Whenever the runtime asks for a Compression Step
the model answers it with a short summary, and a Maintenance Step with a Step
that changes nothing; everything else is the script.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from itertools import groupby
from pathlib import Path

import pytest
import yaml
from helpers.context_completion import wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    ExecutePythonTurn,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    execute_python_turn,
    write_scripted_models,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
)
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.ablation import AblationLevel
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.syscall.recorded_prompt import assemble_recorded_prompt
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
        self.fail_first_compression = False
        self.compression_reply: ScriptedTurn | None = None

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        index = len(self.received_payloads) - 1
        if _asks_for_compression(request.payload):
            self.compression_requests.append(index)
            if self.fail_first_compression and len(self.compression_requests) == 1:
                return "Summary without the required execute_python call."
            # A Compression Step answers with the call alone.
            return (
                self.compression_reply
                if self.compression_reply is not None
                else ExecutePythonTurn(summary="", code=_SUMMARY_CODE)
            )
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
        return None


async def _run_to_return(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    inference: _SummarizingInference,
    *,
    key: str,
    context_window: int = _CONTEXT_WINDOW,
) -> dict[str, object]:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        root,
        inference.port,
        (ScriptedModel(context_window=context_window),),
    )
    async with open_lane_host(root) as host:
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal=_GOAL,
                spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        response = await wait_for_context_completion(host.sdk, SdkContextId(context_id))
        assert isinstance(response, Success), response
        return response.unwrap().model_dump(mode="json")


def _instance(tmp_path: Path, level: AblationLevel) -> Path:
    root = tmp_path / level.value
    root.mkdir(parents=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )
    return root


def _script(pages: int) -> tuple[ScriptedTurn, ...]:
    return (
        *(_page_turn(index) for index in range(pages)),
        execute_python_turn("Returning.", 'return "done"'),
    )


async def _measured_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> int:
    """Tokens in the first request. The context window is not part of that request."""

    with _SummarizingInference(_script(0)) as inference:
        report = await _run_to_return(
            _instance(tmp_path / "baseline", level),
            monkeypatch,
            inference,
            key=f"baseline-{level.value}",
        )
    assert report["status"] == "returned", report
    assert inference.received_payloads
    return inference.input_tokens(inference.received_payloads[0])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs only build and print a string, assign a literal and return a literal.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "level",
    # An unbounded window, a bounded window without retrieval, and a bounded
    # window with retrieval.
    [AblationLevel.MINUS_PI, AblationLevel.MINUS_L, AblationLevel.FULL],
    ids=str,
)
async def test_every_window_compacts_and_falls_back_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    baseline = await _measured_baseline(tmp_path, monkeypatch, level)
    window = _window_above_baseline(baseline)
    with _SummarizingInference(_script(10)) as inference:
        report = await _run_to_return(
            _instance(tmp_path / "run", level),
            monkeypatch,
            inference,
            key=f"compacts-{level.value}",
            context_window=window,
        )
        sizes = [
            inference.input_tokens(payload) for payload in inference.received_payloads
        ]

    assert report["status"] == "returned", report
    assert inference.exhausted_requests == 0
    assert sizes[0] == baseline, sizes
    assert inference.compression_requests, sizes
    first = inference.compression_requests[0]
    after = sizes[first + 1 :]
    later = inference.received_payloads[first + 1 :]
    assert after and max(after) <= window, (
        sizes,
        inference.compression_requests,
        window,
    )
    assert max(sizes) <= window * 1.2, (sizes, window)
    if level is AblationLevel.MINUS_L:
        # Without retrieval the evicted turns leave a summary, not nothing.
        assert any(_SUMMARY_TEXT in json.dumps(payload) for payload in later), sizes


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs only build and print a string, assign a literal and return a literal.",
)
@pytest.mark.anyio
async def test_a_provider_overflow_enters_the_same_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _SummarizingInference(_script(4)) as inference:
        # Refuse the first prompt above half the window as too long, well
        # before the runtime's own budget would cross.
        inference.refuse_once_above = _CONTEXT_WINDOW // 2
        report = await _run_to_return(
            _instance(tmp_path, AblationLevel.MINUS_PI),
            monkeypatch,
            inference,
            key="overflow-compacts",
        )

    assert report["status"] == "returned", report
    assert inference.exhausted_requests == 0
    assert inference.overflow_refusals
    refused = inference.overflow_refusals[0]
    assert inference.compression_requests
    assert inference.compression_requests[0] == refused + 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The provider programs print strings, reject one summary and return a literal.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
async def test_a_failed_compression_retries_its_original_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    with _SummarizingInference(_script(10)) as inference:
        inference.fail_first_compression = True
        report = await _run_to_return(
            _instance(tmp_path, level),
            monkeypatch,
            inference,
            key=f"retry-compaction-{level.value}",
        )

    assert report["status"] == "returned", report
    assert inference.exhausted_requests == 0
    assert len(inference.compression_requests) >= 2
    first, retry = inference.compression_requests[:2]
    assert retry == first + 1


@pytest.mark.anyio
async def test_compression_text_keeps_the_three_round_lane_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _SummarizingInference(_script(10)) as inference:
        inference.compression_reply = "compressed summary written as text"
        report = await _run_to_return(
            _instance(tmp_path, AblationLevel.FULL),
            monkeypatch,
            inference,
            key="compression-text",
        )
    assert report["status"] == "returned"
    rounds = [
        list(group)
        for _, group in groupby(
            enumerate(inference.compression_requests),
            key=lambda pair: pair[1] - pair[0],
        )
    ]
    assert rounds
    assert all(len(group) == 3 for group in rounds)
    assert inference.exhausted_requests == 0


_HELD_FILE = "held-token.txt"
_HELD_SOURCE = (
    "import secrets\n"
    "from pathlib import Path\n"
    "held = secrets.token_hex(16)\n"
    f'Path(me.agentdir, "{_HELD_FILE}").write_text(held)\n'
    "def reveal():\n"
    "    return held\n"
)


def _secret_script(pages: int) -> tuple[ScriptedTurn, ...]:
    return (
        execute_python_turn(
            "Binding a held value and printing the first page.",
            _HELD_SOURCE + _PAGE_CODE,
        ),
        *(_page_turn(index) for index in range(1, pages)),
        execute_python_turn(
            "Reusing the held value without printing it.",
            "again = reveal()\nsame = again == held\n",
        ),
        execute_python_turn("Returning.", 'return "done"'),
    )


def _prompt_sections(prompt: AgentPromptSnapshot) -> tuple[str, ...]:
    parts: list[str] = []
    if prompt.context_prefix is not None:
        parts.extend(section.body for section in prompt.context_prefix.sections)
    if prompt.current_state is not None:
        parts.extend(section.body for section in prompt.current_state.sections)
        parts.extend(section.body for section in prompt.current_state.full_sections)
    for turn in prompt.retained_turns:
        if turn.definition is not None:
            parts.extend(section.body for section in turn.definition.sections)
        if turn.state is not None:
            parts.append(turn.state.rendered_text)
            parts.extend(section.body for section in turn.state.sections)
    return tuple(parts)


_DIRECTORY_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.FUNCTIONS.value,
        AgentDataPlaneSectionKind.HANDLES.value,
        AgentDataPlaneSectionKind.VARIABLES.value,
        AgentDataPlaneSectionKind.INDEX.value,
        AgentDataPlaneSectionKind.MEMORY_INDEX.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
        AgentDataPlaneSectionKind.SUBSCRIPTIONS.value,
    }
)


def _directory_kind(kind: AgentDataPlaneSectionKind | str) -> bool:
    value = kind.value if isinstance(kind, AgentDataPlaneSectionKind) else kind
    if value.endswith("_changes"):
        value = value[: -len("_changes")]
    return value in _DIRECTORY_KINDS


def _automatic_in(prompt: AgentPromptSnapshot) -> bool:
    sections: list[AgentDataPlaneSection] = []
    texts: list[str] = []
    if prompt.context_prefix is not None:
        sections.extend(prompt.context_prefix.sections)
    if prompt.current_state is not None:
        sections.extend(prompt.current_state.sections)
        sections.extend(prompt.current_state.full_sections)
    for turn in prompt.retained_turns:
        if turn.state is not None:
            sections.extend(turn.state.sections)
            texts.append(turn.state.rendered_text)
        if turn.definition is not None:
            sections.extend(turn.definition.sections)
    if any(_directory_kind(section.kind) for section in sections):
        return True
    rendered = "\n".join((*texts, *(section.body for section in sections)))
    return "[State @ Step" in rendered or "[State Changes @ Step" in rendered


def _assembled_prompts(state: ContextState) -> tuple[AgentPromptSnapshot, ...]:
    prompts: list[AgentPromptSnapshot] = []
    for step in state.steps:
        if state.step_prompts.get(step.step_id) is None:
            continue
        prompt = assemble_recorded_prompt(step.step_id, state)
        if prompt is not None:
            prompts.append(prompt)
    return tuple(prompts)


def _holds_secret(prompt: AgentPromptSnapshot, token: str) -> bool:
    observation = prompt.namespace_observation
    if observation is None:
        return False
    return any(
        variable.public_path == "held" and token in variable.bounded_value_excerpt
        for variable in observation.variables
    )


async def _run_secret(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    inference: _SummarizingInference,
    *,
    key: str,
    context_window: int,
) -> tuple[dict[str, object], str, ContextState]:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(
        root,
        inference.port,
        (ScriptedModel(context_window=context_window),),
    )
    async with open_lane_host(root) as host:
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal=_GOAL,
                spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        response = await wait_for_context_completion(host.sdk, SdkContextId(context_id))
        assert isinstance(response, Success), response
        report = response.unwrap().model_dump(mode="json")
        assert isinstance(report, dict)
        raw = await read_test_contextdir_file(root, ContextId(context_id), _HELD_FILE)
        state = host_server_state(host.app).services.runtime.resident_state(
            ContextId(context_id)
        )
    token = raw.decode("utf-8")
    assert len(token) == 32
    assert token not in _HELD_SOURCE
    return report, token, state


def _assert_secret_survives_compaction(
    level: AblationLevel,
    inference: _SummarizingInference,
    token: str,
    state: ContextState,
) -> None:
    payloads = inference.received_payloads
    bind_at = next(
        index
        for index, payload in enumerate(payloads)
        if "secrets.token_hex(16)" in json.dumps(payload)
    )
    later = payloads[bind_at:]
    ordinary = level is AblationLevel.MINUS_PI
    if ordinary:
        assert all(token not in json.dumps(payload) for payload in payloads)
    else:
        visible = [
            payload
            for payload in later
            if not _asks_for_compression(payload) and token in json.dumps(payload)
        ]
        assert visible
    for index in inference.compression_requests:
        newest = _newest_message(payloads[index])
        source_at = newest.find("source_step_range")
        assert source_at >= 0
        # The source asked of Compression follows its range. A projecting
        # request may still carry the value in its state segment, which is
        # ahead of that range. The source itself does not.
        assert token not in newest[source_at:]
        if ordinary:
            assert token not in newest
    after_summary = payloads[inference.compression_requests[0] + 1 :]
    assert any(_SUMMARY_TEXT in json.dumps(payload) for payload in after_summary)
    held = [
        prompt for prompt in _assembled_prompts(state) if _holds_secret(prompt, token)
    ]
    assert held
    summarized = [
        prompt
        for prompt in held
        if any(_SUMMARY_TEXT in body for body in _prompt_sections(prompt))
    ]
    assert summarized
    if ordinary:
        for prompt in (*held, *summarized):
            assert token not in "\n".join(_prompt_sections(prompt))
            assert not _automatic_in(prompt)
        return
    assert any(token in "\n".join(_prompt_sections(prompt)) for prompt in held)
    assert any(
        prompt.current_state is not None
        and any(
            section.kind == AgentDataPlaneSectionKind.VARIABLES
            for section in prompt.current_state.full_sections
        )
        for prompt in held
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed programs write one runtime-generated token, print pages "
        "that do not contain it, and return a literal."
    ),
)
@pytest.mark.anyio
@pytest.mark.parametrize("level", [AblationLevel.FULL, AblationLevel.MINUS_PI], ids=str)
async def test_compaction_does_not_copy_an_unprinted_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: AblationLevel
) -> None:
    baseline = await _measured_baseline(tmp_path, monkeypatch, level)
    window = _window_above_baseline(baseline)
    with _SummarizingInference(_secret_script(6)) as inference:
        report, token, state = await _run_secret(
            _instance(tmp_path / "secret", level),
            monkeypatch,
            inference,
            key=f"secret-window-{level.value}",
            context_window=window,
        )
    assert report["status"] == "returned", report
    assert inference.exhausted_requests == 0
    assert inference.compression_requests
    _assert_secret_survives_compaction(level, inference, token, state)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason=(
        "The fixed programs write one runtime-generated token, print pages "
        "that do not contain it, and return a literal."
    ),
)
@pytest.mark.anyio
async def test_provider_overflow_does_not_copy_an_unprinted_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _SummarizingInference(_secret_script(4)) as inference:
        inference.refuse_once_above = _CONTEXT_WINDOW // 2
        report, token, state = await _run_secret(
            _instance(tmp_path, AblationLevel.MINUS_PI),
            monkeypatch,
            inference,
            key="secret-overflow",
            context_window=_CONTEXT_WINDOW,
        )
    assert report["status"] == "returned", report
    assert inference.exhausted_requests == 0
    assert inference.overflow_refusals
    assert inference.compression_requests
    assert inference.compression_requests[0] == inference.overflow_refusals[0] + 1
    _assert_secret_survives_compaction(AblationLevel.MINUS_PI, inference, token, state)
