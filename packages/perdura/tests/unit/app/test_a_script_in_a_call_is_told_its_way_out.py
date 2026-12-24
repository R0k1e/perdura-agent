"""What the model is told when a whole script inside a command cannot be read."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.app.code_run_submission import ModelAnswerRejected, read_code_call
from perdura.app.code_tool_contract import CODE_TOOL_NAME

# The script's own quote ends the literal early, so no repair can read it.
_SCRIPT_IN_A_COMMAND = (
    "session = await shell.new_session()\n"
    "await session.spawn(['bash', '-lc', \"python3 - <<'PY'\n"
    'print("one")\n'
    'PY"], timeout=60)\n'
)


def _refusal(code: str) -> str:
    answer = ModelCompletion(
        content="",
        finish_reason="tool_calls",
        usage=UsageMetrics(),
        tool_calls=(
            ModelToolCall(
                call_id="call-1", name=CODE_TOOL_NAME, arguments={"code": code}
            ),
        ),
    )
    with pytest.raises(ModelAnswerRejected) as refused:
        read_code_call(answer)
    return str(refused.value)


def test_code_that_does_not_parse_is_refused_with_its_syntax_error() -> None:
    assert "SyntaxError at line 1" in _refusal("if True print('x')")
    assert "SyntaxError at line 2" in _refusal(_SCRIPT_IN_A_COMMAND)


@pytest.mark.xfail(
    strict=True,
    reason="Only the deleted Step form named the way out: a file run by the Shell.",
)
def test_a_script_inside_a_command_is_told_to_go_to_a_file() -> None:
    assert "file" in _refusal(_SCRIPT_IN_A_COMMAND)
