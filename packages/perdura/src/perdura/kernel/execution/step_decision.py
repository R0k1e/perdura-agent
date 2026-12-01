"""Closed replayable decisions produced before one Step executes."""

from __future__ import annotations

import ast
from enum import StrEnum, unique

from perdura.abi.execution.canonical_code import ParseResult, parse_agent_code
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import SyscallName
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.kernel.execution.step_sentences import (
    AgentSentence,
    StepSentence,
    step_sentence,
)
from pydantic import BaseModel, ConfigDict, Field

PARSER_VERSION = "execute-python-tool-v1"
EXECUTE_PYTHON_TOOL_NAME = "execute_python"
MODEL_INFER_SYSCALL = SyscallName("model.infer")
COMPLETION_PARSE_ERROR_LOCATION = "LiveAgentStepExecution.run.parse_completion"
# SPAWN-INPUT-003: appended to a SyntaxError reason when the rejected body
# still holds a script broken across lines inside a quoted argv string -- one
# whose own quotes end the literal, so reading its line breaks as escapes did
# not make it parse -- so the Agent is pointed at what the static instruction
# teaches for a script instead of only seeing "unterminated string literal".
# The clause is constant: the no-progress limit compares the full
# StepError.summary, and a varying excerpt would make each repeat of one
# failure a new observation.
HEREDOC_IN_ARGV_REMEDY = (
    "do a few lines of Python in the Step itself; write a longer script to a "
    "file with open() and run that file through the Shell session, not as a "
    "heredoc or an inline script body inside argv"
)
PARSE_BLOCK_DID_NOT_RUN = (
    "this block did not run, so names assigned in it are not bound"
)


class StepCompletionRefused(ValueError):
    """An invalid completion shape with an actionable Agent sentence."""

    def __init__(self, summary: str, *, agent_sentence: str) -> None:
        super().__init__(summary)
        self.agent_sentence = agent_sentence


class StepCodeDidNotParse(ValueError):
    """Step code Python refused to parse, stated for the log and for the Agent.

    ``str()`` is the developer-log summary the failure signature keys on. The
    Agent reads ``agent_sentence``: that the code did not parse and did not
    run, the SyntaxError with its line, and that no name was bound.
    """

    def __init__(
        self,
        *,
        syntax_error: str,
        script_in_quoted_argv: bool,
        agent_syntax_error: str | None = None,
    ) -> None:
        reason = f"{syntax_error}; {PARSE_BLOCK_DID_NOT_RUN}"
        if script_in_quoted_argv:
            reason = f"{reason}; {HEREDOC_IN_ARGV_REMEDY}"
        super().__init__(
            f"canonical_code_from_model_completion: invalid executable code; "
            f"reason={reason}"
        )
        self.syntax_error = syntax_error
        self.agent_syntax_error = agent_syntax_error or syntax_error
        self.script_in_quoted_argv = script_in_quoted_argv

    @property
    def agent_sentence(self) -> str:
        sentence = self.agent_syntax_error
        if not self.script_in_quoted_argv:
            return sentence
        remedy = HEREDOC_IN_ARGV_REMEDY[0].upper() + HEREDOC_IN_ARGV_REMEDY[1:]
        return f"{sentence} {remedy}."


@unique
class StepCompletionShape(StrEnum):
    """What one live Step completion is, before anything executes."""

    EXECUTE = "execute"
    EXECUTE_FIRST_OF_MANY = "execute_first_of_many"
    NO_CALL = "no_call"
    MALFORMED_CALL = "malformed_call"
    CUT_AT_LIMIT = "cut_at_limit"
    FILTERED = "filtered"


@unique
class AgentCompletionParsePolicy(StrEnum):
    NORMAL = "normal"
    COMPRESSION = "compression"


class ParsedAgentCompletion(BaseModel):
    """One validated Agent summary and its canonical executable code."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str | None
    canonical_code: str = Field(min_length=1)


def classify_step_completion(
    completion: ModelCompletion,
    *,
    mode: StepMode,
) -> StepCompletionShape:
    """Classify provider evidence once, independently of Step mode."""

    if completion.finish_reason == "length":
        return StepCompletionShape.CUT_AT_LIMIT
    if completion.finish_reason == "content_filter":
        return StepCompletionShape.FILTERED
    if completion.finish_reason == "max_messages":
        return StepCompletionShape.NO_CALL
    if completion.malformed_call is not None:
        return StepCompletionShape.MALFORMED_CALL
    if completion.tool_calls:
        if len(completion.tool_calls) + len(completion.additional_calls) > 1:
            return StepCompletionShape.EXECUTE_FIRST_OF_MANY
        return StepCompletionShape.EXECUTE
    return StepCompletionShape.NO_CALL


def unexecuted_call_notice(
    completion: ModelCompletion, *, mode: StepMode
) -> AgentSentence | None:
    """The result's statement about calls this completion did not execute."""

    if mode is StepMode.COMPRESSION:
        return None
    if (
        classify_step_completion(completion, mode=mode)
        is not StepCompletionShape.EXECUTE_FIRST_OF_MANY
    ):
        return None
    return step_sentence(
        StepSentence.SEVERAL,
        n=len(completion.tool_calls) + len(completion.additional_calls) - 1,
    )


def executed_call(completion: ModelCompletion) -> ModelToolCall | None:
    """The call a Step runs: its completion's first, or None without one.

    The one Step-side answer to which call a reply's Step is. Every reader that
    executes, replays or measures a Step's call reads it here; a later call,
    in `additional_calls` or in a record written before the ABI split them,
    is never executed or replayed. The result states how many did not run.
    """

    return completion.tool_calls[0] if completion.tool_calls else None


def parse_agent_completion(
    completion: ModelCompletion,
    *,
    policy: AgentCompletionParsePolicy,
) -> ParsedAgentCompletion:
    """Parse the sole Agent completion shape for execution and presentation."""

    shape = classify_step_completion(
        completion,
        mode=StepMode.COMPRESSION
        if policy is AgentCompletionParsePolicy.COMPRESSION
        else StepMode.NORMAL,
    )
    if (
        policy is AgentCompletionParsePolicy.COMPRESSION
        and shape is StepCompletionShape.EXECUTE_FIRST_OF_MANY
    ):
        raise StepCompletionRefused(
            "parse_agent_completion: compression requires exactly one native call",
            agent_sentence=step_sentence(StepSentence.COMPRESSION_FORMAT),
        )
    tool_call = executed_call(completion)
    if (
        shape
        in {StepCompletionShape.EXECUTE, StepCompletionShape.EXECUTE_FIRST_OF_MANY}
        and tool_call is not None
    ):
        return _parse_native_tool_completion(completion, tool_call, policy=policy)
    no_call = (
        StepSentence.COMPRESSION_NO_CALL
        if policy is AgentCompletionParsePolicy.COMPRESSION
        else StepSentence.NO_CALL_CORRECTION
    )
    raise StepCompletionRefused(
        "parse_agent_completion: completion carries no executable native call",
        agent_sentence=step_sentence(
            {
                StepCompletionShape.NO_CALL: no_call,
                StepCompletionShape.MALFORMED_CALL: StepSentence.MALFORMED,
                StepCompletionShape.CUT_AT_LIMIT: StepSentence.OUTPUT_LIMIT,
                StepCompletionShape.FILTERED: StepSentence.FILTERED,
            }[shape]
        ),
    )


def _parse_native_tool_completion(
    completion: ModelCompletion,
    tool_call: ModelToolCall,
    *,
    policy: AgentCompletionParsePolicy,
) -> ParsedAgentCompletion:
    if tool_call.name != EXECUTE_PYTHON_TOOL_NAME:
        raise StepCompletionRefused(
            "parse_agent_completion: unexpected native tool call; "
            f"expected={EXECUTE_PYTHON_TOOL_NAME!r} actual={tool_call.name!r}",
            agent_sentence=step_sentence(StepSentence.WRONG_TOOL),
        )
    raw_code = tool_call.arguments.get("code")
    if not isinstance(raw_code, str) or not raw_code.strip():
        raise StepCompletionRefused(
            "parse_agent_completion: execute_python tool call requires non-empty "
            "string argument 'code'",
            agent_sentence=step_sentence(StepSentence.EMPTY_CODE),
        )
    canonical_code = _canonicalize_executable_code(raw_code)
    raw_summary = completion.content.strip()
    if policy is AgentCompletionParsePolicy.COMPRESSION:
        if raw_summary:
            raise StepCompletionRefused(
                "parse_agent_completion: compression must contain only the "
                f"execute_python tool call; summary={raw_summary!r}",
                agent_sentence=step_sentence(StepSentence.COMPRESSION_FORMAT),
            )
        return ParsedAgentCompletion(summary=None, canonical_code=canonical_code)
    # Any number of lines: a surface that shows the summary on one line
    # escapes and bounds it there, rather than this parser discarding a valid
    # Step over its accompanying text.
    return ParsedAgentCompletion(
        summary=raw_summary or None,
        canonical_code=canonical_code,
    )


def _holds_script_in_quoted_argv(raw_code: str, parsed: ParseResult) -> bool:
    if parsed.unrepaired_quoted_line_breaks == 0:
        return False
    return "<<" in raw_code or "-lc" in raw_code


def _syntax_location(code: str, fallback: str) -> str:
    try:
        ast.parse(code)
    except SyntaxError as error:
        line = error.lineno or 1
        column = error.offset or 1
        source = (error.text or "").rstrip("\n")
        return (
            f"SyntaxError at line {line}, column {column}: {error.msg}\n"
            f"{source}\n{' ' * (column - 1)}^"
        )
    return fallback


def _canonicalize_executable_code(raw_code: str) -> str:
    parsed = parse_agent_code(raw_code)
    if parsed.error is not None:
        if parsed.error.startswith("SyntaxError"):
            raise StepCodeDidNotParse(
                syntax_error=parsed.error,
                agent_syntax_error=_syntax_location(
                    parsed.canonical_code, parsed.error
                ),
                script_in_quoted_argv=_holds_script_in_quoted_argv(raw_code, parsed),
            )
        raise ValueError(
            "canonical_code_from_model_completion: invalid executable code; "
            f"reason={parsed.error}"
        )
    return parsed.canonical_code


__all__ = [
    "COMPLETION_PARSE_ERROR_LOCATION",
    "EXECUTE_PYTHON_TOOL_NAME",
    "HEREDOC_IN_ARGV_REMEDY",
    "MODEL_INFER_SYSCALL",
    "PARSER_VERSION",
    "PARSE_BLOCK_DID_NOT_RUN",
    "AgentCompletionParsePolicy",
    "ParsedAgentCompletion",
    "StepCodeDidNotParse",
    "StepCompletionRefused",
    "StepCompletionShape",
    "classify_step_completion",
    "executed_call",
    "parse_agent_completion",
    "unexecuted_call_notice",
]
