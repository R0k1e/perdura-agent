from __future__ import annotations

import ast
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.expected_failure import (
    ExpectedFailure,
    expected_failure_sentence,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelAdditionalCall,
    ModelCompletion,
    ModelToolCall,
    UsageMetrics,
)
from perdura.kernel.execution.step_decision import (
    HEREDOC_IN_ARGV_REMEDY,
    PARSE_BLOCK_DID_NOT_RUN,
    AgentCompletionParsePolicy,
    ParsedAgentCompletion,
    StepCodeDidNotParse,
    StepCompletionRefused,
    StepCompletionShape,
    classify_step_completion,
    parse_agent_completion,
    unexecuted_call_notice,
)


def _completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        finish_reason="stop",
        usage=UsageMetrics(
            input_tokens=11,
            cached_input_tokens=3,
            output_tokens=7,
            total_tokens=18,
            total_cost=0.25,
            cost_basis=CostBasis.PRICE_TABLE,
        ),
    )


def _native_completion(
    code: str,
    *,
    summary: str = "Executing the observed plan.",
) -> ModelCompletion:
    return ModelCompletion(
        content=summary,
        finish_reason="tool_calls",
        usage=UsageMetrics(),
        tool_calls=(
            ModelToolCall(
                call_id="call-1",
                name="execute_python",
                arguments={"code": code},
            ),
        ),
    )


def test_native_execute_python_call_supplies_summary_and_code() -> None:
    parsed = parse_agent_completion(
        _native_completion("value = \u2018ok\u2019"),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert parsed == ParsedAgentCompletion(
        summary="Executing the observed plan.",
        canonical_code="value = 'ok'",
    )


def test_native_tool_only_completion_is_valid_for_compression() -> None:
    parsed = parse_agent_completion(
        _native_completion(
            "compressed_code_history = 'done'",
            summary="",
        ),
        policy=AgentCompletionParsePolicy.COMPRESSION,
    )

    assert parsed.summary is None
    assert parsed.canonical_code == "compressed_code_history = 'done'"


@pytest.mark.parametrize("additional_call_storage", ["received", "recorded"])
def test_compression_refuses_multiple_calls_while_normal_keeps_its_first(
    additional_call_storage: str,
) -> None:
    code = "compressed_code_history = 'retained history'"
    first = _native_completion(code, summary="")
    extra_code = "unrelated_business_action()"
    completion = (
        first.model_copy(
            update={
                "additional_calls": (
                    ModelAdditionalCall(
                        call_id="call-2",
                        name="execute_python",
                        arguments=json.dumps({"code": extra_code}),
                    ),
                )
            }
        )
        if additional_call_storage == "received"
        else first.model_copy(
            update={
                "tool_calls": (
                    *first.tool_calls,
                    ModelToolCall(
                        call_id="call-2",
                        name="execute_python",
                        arguments={"code": extra_code},
                    ),
                )
            }
        )
    )

    with pytest.raises(StepCompletionRefused):
        parse_agent_completion(
            completion, policy=AgentCompletionParsePolicy.COMPRESSION
        )

    ordinary = parse_agent_completion(
        completion, policy=AgentCompletionParsePolicy.NORMAL
    )
    assert ordinary.canonical_code == code
    assert unexecuted_call_notice(completion, mode=StepMode.COMPRESSION) is None
    assert unexecuted_call_notice(completion, mode=StepMode.NORMAL) is not None


def test_a_completion_recorded_with_two_calls_executes_its_first() -> None:
    """ONE-CALL-004: no count check; the first call is the Step's decision."""

    completion = _native_completion("value = 1").model_copy(
        update={
            "tool_calls": (
                _native_completion("value = 1").tool_calls[0],
                ModelToolCall(
                    call_id="call-2",
                    name="execute_python",
                    arguments={"code": "value = 2"},
                ),
            )
        }
    )

    parsed = parse_agent_completion(
        completion,
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert parsed.canonical_code == "value = 1"


@pytest.mark.parametrize(
    "output",
    [
        "Still nothing new. Parking until next wake.",
        "First line.\nSecond line.",
        # A legacy tag-shaped body is words, not code: the deleted `<python>`
        # fallback is not reactivated, and the reply still only parks.
        "Returning the normalized value.\n<python>\nvalue = 1\n</python>",
    ],
)
def test_a_normal_reply_without_a_call_is_the_suspend_decision(output: str) -> None:
    """REPLY-PARK-001/002: the text is the summary, the code is suspend()."""

    with pytest.raises(ValueError):
        parse_agent_completion(
            _completion(output), policy=AgentCompletionParsePolicy.NORMAL
        )


@pytest.mark.parametrize(
    ("output", "policy"),
    [
        pytest.param("   \n", AgentCompletionParsePolicy.NORMAL, id="blank-normal"),
        pytest.param(
            "Compressed.", AgentCompletionParsePolicy.COMPRESSION, id="compression"
        ),
    ],
)
def test_a_completion_with_no_call_and_no_reply_is_rejected(
    output: str,
    policy: AgentCompletionParsePolicy,
) -> None:
    with pytest.raises(ValueError, match="carries no executable native call"):
        parse_agent_completion(_completion(output), policy=policy)


@pytest.mark.parametrize(
    ("mode", "content", "with_call", "shape"),
    [
        (StepMode.NORMAL, "text", True, StepCompletionShape.EXECUTE),
        (StepMode.COMPRESSION, "", True, StepCompletionShape.EXECUTE),
        (StepMode.NORMAL, "text", False, StepCompletionShape.NO_CALL),
        (StepMode.NORMAL, " \n\t", False, StepCompletionShape.NO_CALL),
        (StepMode.MAINTENANCE, "text", False, StepCompletionShape.NO_CALL),
        (StepMode.COMPRESSION, "text", False, StepCompletionShape.NO_CALL),
    ],
)
def test_a_step_completion_has_exactly_one_shape(
    mode: StepMode,
    content: str,
    with_call: bool,
    shape: StepCompletionShape,
) -> None:
    completion = (
        _native_completion("result = 1", summary=content)
        if with_call
        else _completion(content)
    )

    assert classify_step_completion(completion, mode=mode) is shape


def test_native_completion_accepts_the_prompt_executable_code_marker() -> None:
    parsed = parse_agent_completion(
        _native_completion(
            "# executable code\nawait suspend()\n",
            summary="I am greeting the user.",
        ),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert parsed.summary == "I am greeting the user."
    assert parsed.canonical_code == "# executable code\nawait suspend()\n"


def test_native_normal_completion_accepts_code_without_summary() -> None:
    parsed = parse_agent_completion(
        _native_completion("value = 1", summary=""),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert parsed.summary is None
    assert parsed.canonical_code == "value = 1"


def test_native_completion_requires_non_empty_code() -> None:
    with pytest.raises(ValueError, match="non-empty string argument 'code'"):
        parse_agent_completion(
            _native_completion(""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )


@given(
    lines=st.lists(
        st.text(
            alphabet=st.characters(blacklist_categories=("Cs",)),
            min_size=1,
        ).filter(lambda line: line.strip() != ""),
        min_size=2,
        max_size=6,
    )
)
def test_normal_completion_keeps_multi_line_text_as_its_summary(
    lines: list[str],
) -> None:
    text = "\n".join(lines)

    parsed = parse_agent_completion(
        _native_completion("return {'answer': 42}", summary=f"\n{text}\n\n"),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert parsed.summary == text.strip()
    assert parsed.canonical_code == "return {'answer': 42}"


def test_a_compression_reply_without_a_call_uses_the_compression_sentence() -> None:
    with pytest.raises(StepCompletionRefused) as refused:
        parse_agent_completion(
            _completion("The supplied history follows."),
            policy=AgentCompletionParsePolicy.COMPRESSION,
        )
    with pytest.raises(StepCompletionRefused) as normal:
        parse_agent_completion(
            _completion("The supplied history follows."),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    assert refused.value.agent_sentence != normal.value.agent_sentence


def test_compression_completion_with_text_is_rejected() -> None:
    with pytest.raises(ValueError, match="compression must contain only"):
        parse_agent_completion(
            _native_completion(
                "compressed_code_history = 'done'",
                summary="Compressing.\nTwo lines.",
            ),
            policy=AgentCompletionParsePolicy.COMPRESSION,
        )


# A real line break inside the quoted argv string, which is how a `\n` the model
# under-escaped in its JSON `code` argument arrives.
_SCRIPT_IN_QUOTED_ARGV_BLOCK = (
    "session = await shell.new_session()\n"
    "await session.spawn(['bash', '-lc', \"python3 - <<'PY'\n"
    "print(1)\n"
    'PY"], timeout=60)\n'
)
# The same call, but the script uses the literal's own quote character, so the
# literal ends early whatever its line breaks are read as.
_HEREDOC_IN_ARGV_BLOCK = _SCRIPT_IN_QUOTED_ARGV_BLOCK.replace(
    "print(1)", 'print("one")'
)


def _string_constants(code: str) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def test_a_raw_line_break_in_a_quoted_literal_is_read_as_its_escape() -> None:
    # What a provider adapter hands over after json.loads: the model wrote
    # \n where the JSON needed \\n, so the literal holds a real line feed.
    arguments = json.loads(r"""{"code": "text = \"first\nsecond\"\nprint(text)"}""")
    assert arguments["code"] == 'text = "first\nsecond"\nprint(text)'
    completion = ModelCompletion(
        content="Printing two lines.",
        finish_reason="tool_calls",
        usage=UsageMetrics(),
        tool_calls=(
            ModelToolCall(call_id="call-1", name="execute_python", arguments=arguments),
        ),
    )

    parsed = parse_agent_completion(
        completion, policy=AgentCompletionParsePolicy.NORMAL
    )

    assert _string_constants(parsed.canonical_code) == ["first\nsecond"]
    assert parsed.summary == "Printing two lines."


def test_a_script_in_a_quoted_argv_string_becomes_a_step() -> None:
    parsed = parse_agent_completion(
        _native_completion(_SCRIPT_IN_QUOTED_ARGV_BLOCK, summary=""),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert "python3 - <<'PY'\nprint(1)\nPY" in _string_constants(parsed.canonical_code)


def test_code_that_parses_as_submitted_is_the_canonical_code() -> None:
    code = (
        'banner = """first\nsecond"""\njoined = "kept \\\njoined"\nshifted = 1 << 2\n'
    )

    parsed = parse_agent_completion(
        _native_completion(code), policy=AgentCompletionParsePolicy.NORMAL
    )

    assert parsed.canonical_code == code


def test_heredoc_in_argv_syntax_error_names_stdin_remedy() -> None:
    with pytest.raises(ValueError) as raised:
        parse_agent_completion(
            _native_completion(_HEREDOC_IN_ARGV_BLOCK, summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    message = str(raised.value)
    assert "SyntaxError" in message
    assert PARSE_BLOCK_DID_NOT_RUN in message
    assert HEREDOC_IN_ARGV_REMEDY in message
    assert message.index(PARSE_BLOCK_DID_NOT_RUN) < message.index(
        HEREDOC_IN_ARGV_REMEDY
    )


def test_heredoc_in_argv_syntax_error_suffix_is_stable() -> None:
    def parse_message() -> str:
        with pytest.raises(ValueError) as raised:
            parse_agent_completion(
                _native_completion(_HEREDOC_IN_ARGV_BLOCK, summary=""),
                policy=AgentCompletionParsePolicy.NORMAL,
            )
        return str(raised.value)

    first = parse_message()
    second = parse_message()
    assert first == second
    assert PARSE_BLOCK_DID_NOT_RUN in first
    assert HEREDOC_IN_ARGV_REMEDY in first


def test_a_syntax_error_beside_a_shift_operator_does_not_name_stdin_remedy() -> None:
    with pytest.raises(ValueError) as raised:
        parse_agent_completion(
            _native_completion("flags = 1 << 2\nif True print(flags)", summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    message = str(raised.value)
    assert PARSE_BLOCK_DID_NOT_RUN in message
    assert HEREDOC_IN_ARGV_REMEDY not in message


def test_a_failed_repair_reports_the_error_of_the_submitted_code() -> None:
    with pytest.raises(SyntaxError) as submitted:
        ast.parse(_HEREDOC_IN_ARGV_BLOCK)
    with pytest.raises(ValueError) as raised:
        parse_agent_completion(
            _native_completion(_HEREDOC_IN_ARGV_BLOCK, summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    message = str(raised.value)
    assert f"line {submitted.value.lineno}" in message
    assert submitted.value.msg in message


def test_unrelated_syntax_error_does_not_name_stdin_remedy() -> None:
    with pytest.raises(ValueError) as raised:
        parse_agent_completion(
            _native_completion("if True print('x')", summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    message = str(raised.value)
    assert "SyntaxError" in message
    assert PARSE_BLOCK_DID_NOT_RUN in message
    assert HEREDOC_IN_ARGV_REMEDY not in message


@given(st.text(alphabet="abc_0123456789 =+\n", min_size=1).filter(str.strip))
def test_completion_code_parsing_is_deterministic(code: str) -> None:
    try:
        compile(code, "<test>", "exec")
    except SyntaxError:
        return

    first = parse_agent_completion(
        _native_completion(code, summary="Valid summary."),
        policy=AgentCompletionParsePolicy.NORMAL,
    )
    second = parse_agent_completion(
        _native_completion(code, summary="Valid summary."),
        policy=AgentCompletionParsePolicy.NORMAL,
    )

    assert first == second


def test_code_that_does_not_parse_is_an_expected_failure_with_its_own_sentence() -> (
    None
):
    with pytest.raises(StepCodeDidNotParse) as raised:
        parse_agent_completion(
            _native_completion("if True print('x')", summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    refusal = raised.value
    assert isinstance(refusal, ExpectedFailure)
    assert expected_failure_sentence(refusal) == refusal.agent_sentence
    assert refusal.script_in_quoted_argv is False
    # The Agent gets the source location and excerpt independently of the log.
    assert refusal.agent_sentence == refusal.agent_syntax_error
    assert "if True print('x')" in refusal.agent_sentence.splitlines()
    assert "^" in refusal.agent_sentence
    assert refusal.agent_sentence != str(refusal)
    assert HEREDOC_IN_ARGV_REMEDY not in str(refusal)


def test_a_script_in_quoted_argv_is_marked_on_the_refusal() -> None:
    with pytest.raises(StepCodeDidNotParse) as raised:
        parse_agent_completion(
            _native_completion(_HEREDOC_IN_ARGV_BLOCK, summary=""),
            policy=AgentCompletionParsePolicy.NORMAL,
        )

    refusal = raised.value
    assert refusal.script_in_quoted_argv is True
    plain = StepCodeDidNotParse(
        syntax_error=refusal.syntax_error,
        agent_syntax_error=refusal.agent_syntax_error,
        script_in_quoted_argv=False,
    )
    assert refusal.agent_sentence.startswith(plain.agent_sentence)
    assert len(refusal.agent_sentence) > len(plain.agent_sentence)


def test_syntax_source_excerpts_do_not_change_the_failure_signature() -> None:
    failures: list[StepCodeDidNotParse] = []
    for code in ("def broken(:\n    pass\n", "def rename(:\n    pass\n"):
        with pytest.raises(StepCodeDidNotParse) as caught:
            parse_agent_completion(
                _native_completion(code), policy=AgentCompletionParsePolicy.NORMAL
            )
        failures.append(caught.value)

    assert str(failures[0]) == str(failures[1])
    assert failures[0].agent_sentence != failures[1].agent_sentence
