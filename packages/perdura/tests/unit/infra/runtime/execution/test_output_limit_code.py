"""A cut reply shows the bounded beginning of its code, and an empty length
completion is accepted."""

from __future__ import annotations

import json

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ScriptedLLMService
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelToolCall,
    UsageMetrics,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.execution.output_limit_code import (
    OUTPUT_LIMIT_EXCERPT_CHARS,
    salvage_output_limit_code,
)
from perdura.infra.runtime.inference.output_processor import (
    InferenceDecisionStatus,
    OutputProcessor,
)
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from returns.pipeline import is_successful
from returns.result import Success


def _cut(code: str, keep: int) -> ModelCompletion:
    """The raw arguments of an execute_python call cut after `keep` characters."""

    raw = json.dumps({"code": code})
    return ModelCompletion(
        content=raw[:keep], usage=UsageMetrics(), finish_reason="length"
    )


def test_cut_arguments_show_their_code_even_when_no_prefix_parses() -> None:
    code = 'body = """\nfirst line\nsecond line\n"""\nprint(body)\n'
    completion = _cut(code, len(json.dumps({"code": code})) // 2)
    shown = salvage_output_limit_code(completion, tool_name="execute_python")
    assert shown
    assert code.startswith(shown)
    assert 'body = """\nfirst line' in shown


def test_long_cut_code_is_shown_from_its_beginning_and_bounded() -> None:
    lines = [f"row_{index} = {index}\n" for index in range(2_000)]
    code = "".join(lines)
    shown = salvage_output_limit_code(
        _cut(code, len(json.dumps({"code": code})) - 5), tool_name="execute_python"
    )
    assert shown.startswith("".join(lines[:50]))
    assert lines[-10] not in shown
    assert len(shown) < OUTPUT_LIMIT_EXCERPT_CHARS + 200


def test_escapes_decode_and_an_escape_the_cut_split_is_dropped() -> None:
    code = "name = 'café \U0001f600'\nnext = 1\n"
    raw = json.dumps({"code": code})  # ASCII-escaped, as some models send it
    cut_inside_escape = raw.index("\\ud83d") + 3
    completion = ModelCompletion(
        content=raw[:cut_inside_escape], usage=UsageMetrics(), finish_reason="length"
    )
    assert (
        salvage_output_limit_code(completion, tool_name="execute_python")
        == "name = 'café "
    )
    whole_pair = raw.index("next")
    completion = ModelCompletion(
        content=raw[:whole_pair], usage=UsageMetrics(), finish_reason="length"
    )
    assert (
        salvage_output_limit_code(completion, tool_name="execute_python")
        == "name = 'café \U0001f600'\n"
    )


def test_a_parsed_call_keeps_its_own_source() -> None:
    code = "kept = 1\nprint(kept)\n"
    completion = ModelCompletion(
        content="note",
        usage=UsageMetrics(),
        finish_reason="length",
        tool_calls=(
            ModelToolCall(
                call_id="call_1",
                name="execute_python",
                arguments={"code": code},
            ),
        ),
    )
    assert salvage_output_limit_code(completion, tool_name="execute_python") == code


@given(content=st.from_regex(r"[a-z_][a-z_0-9]{0,20} = [0-9]{1,8}", fullmatch=True))
@example(content="kept = 1")
@example(content='{"note": "kept = 1')
def test_prose_is_not_code(content: str) -> None:
    completion = ModelCompletion(
        content=content, usage=UsageMetrics(), finish_reason="length"
    )
    assert salvage_output_limit_code(completion, tool_name="execute_python") == ""


def test_a_call_that_is_not_execute_python_is_not_code() -> None:
    completion = ModelCompletion(
        content='{"code": "kept = 1\\n"}',
        usage=UsageMetrics(),
        finish_reason="length",
        tool_calls=(
            ModelToolCall(
                call_id="call_1",
                name="other",
                arguments={"code": "kept = 1\n"},
            ),
        ),
    )
    assert salvage_output_limit_code(completion, tool_name="execute_python") == ""


def _service(
    completion: ModelCompletion, *, output_processor: OutputProcessor | None = None
) -> SingleCallInferenceService:
    return SingleCallInferenceService(
        config=ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="m",
            models={"m": ModelConfig(model_name="gpt-test", provider="openai")},
        ),
        model_name="m",
        llm_service=ScriptedLLMService([Success(completion)]),
        output_processor=output_processor,
        provider_capability_resolver=lambda _name: None,
    )


@pytest.mark.anyio
async def test_an_empty_length_completion_is_accepted() -> None:
    usage = UsageMetrics()
    decision = OutputProcessor().assess_success("", usage, "length")
    assert decision.status is InferenceDecisionStatus.ACCEPT
    completion = ModelCompletion(content="", usage=usage, finish_reason="length")
    result = await _service(completion).complete(
        [{"role": "user", "content": "Execute the next step."}],
        deadline=create_local_deadline(60),
    )
    assert is_successful(result)
    assert result.unwrap().finish_reason == "length"
    assert result.unwrap().content == ""


@pytest.mark.anyio
async def test_an_empty_stop_completion_is_preserved_for_step_classification() -> None:
    usage = UsageMetrics()
    decision = OutputProcessor().assess_success("", usage, "stop")
    assert decision.status is InferenceDecisionStatus.ACCEPT
    completion = ModelCompletion(content="", usage=usage, finish_reason="stop")
    result = await _service(completion).complete(
        [{"role": "user", "content": "Execute the next step."}],
        deadline=create_local_deadline(60),
    )
    assert is_successful(result)
    assert result.unwrap().content == ""
    assert result.unwrap().tool_calls == ()
