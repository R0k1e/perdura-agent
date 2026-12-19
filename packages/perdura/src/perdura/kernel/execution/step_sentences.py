"""The Agent's statements about a completion that ran no call or only one."""

from enum import StrEnum
from typing import Annotated

from perdura.abi.plugin.provider import ProviderError, ProviderErrorCode
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, UpstreamErrorText
from perdura.kernel.execution.code_history_compression import COMPRESSION_OUTPUT_NAME
from pydantic import StringConstraints, TypeAdapter

AgentSentence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_SENTENCE = TypeAdapter(AgentSentence)


class StepSentence(StrEnum):
    PARSE_GUIDE = "parse_guide"
    CONTEXT_OVERFLOW = "context_overflow"
    NO_CALL_CORRECTION = "no_call_correction"
    NO_CALL_EXHAUSTED = "no_call_exhausted"
    MALFORMED = "malformed"
    SEVERAL = "several"
    FILTERED = "filtered"
    OUTPUT_LIMIT = "output_limit"
    OUTPUT_LIMIT_CODE = "output_limit_code"
    ITEM_CEILING = "item_ceiling"
    COMPRESSION_FORMAT = "compression_format"
    COMPRESSION_NO_CALL = "compression_no_call"
    PROVIDER_FAILURE = "provider_failure"
    WRONG_TOOL = "wrong_tool"
    EMPTY_CODE = "empty_code"
    COMPRESSION_CODE = "compression_code"
    COMPRESSION_RESULT = "compression_result"
    COMPRESSION_EMPTY = "compression_empty"
    COMPRESSION_SOURCE_CHANGED = "compression_source_changed"
    COMPRESSION_NOT_SHORTER = "compression_not_shorter"

    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_TIMEOUT_ATTEMPTS = "provider_timeout_attempts"
    PROVIDER_UNREACHABLE = "provider_unreachable"
    PROVIDER_UNREACHABLE_ATTEMPTS = "provider_unreachable_attempts"
    PROVIDER_CREDENTIALS = "provider_credentials"
    PROVIDER_NO_EXECUTABLE = "provider_no_executable"
    PROVIDER_FAILED = "provider_failed"
    PROVIDER_FAILED_ATTEMPTS = "provider_failed_attempts"
    PROVIDER_OVERFLOW = "provider_overflow"
    PROVIDER_RETRIED = "provider_retried"
    PROVIDER_UPSTREAM = "provider_upstream"


_SENTENCES: dict[StepSentence, AgentSentence] = {
    StepSentence.PARSE_GUIDE: _SENTENCE.validate_python(
        "No code ran and no names changed. Correct the call or code before executing again."
    ),
    StepSentence.CONTEXT_OVERFLOW: _SENTENCE.validate_python(
        "The previous request exceeded the model context window. Earlier output must be moved out or compacted before another request."
    ),
    StepSentence.NO_CALL_CORRECTION: _SENTENCE.validate_python(
        "Your reply had no execute_python call, so nothing ran: text and Markdown code blocks are not executed. Call execute_python; send messages and return results inside it."
    ),
    StepSentence.NO_CALL_EXHAUSTED: _SENTENCE.validate_python(
        "Your last replies ran nothing: they carried no execute_python call, and text or Markdown code blocks are not executed. Call execute_python; send messages and return results inside it."
    ),
    StepSentence.MALFORMED: _SENTENCE.validate_python(
        "Your execute_python call could not be read (its arguments were not valid JSON), so nothing ran. Call it again with the code as its argument."
    ),
    StepSentence.SEVERAL: _SENTENCE.validate_python(
        "Only the first execute_python call in a reply runs; {n} later calls did not run."
    ),
    StepSentence.FILTERED: _SENTENCE.validate_python(
        "The provider withheld this reply (content filter), so nothing ran."
    ),
    StepSentence.OUTPUT_LIMIT: _SENTENCE.validate_python(
        "The previous reply was cut at the output limit and was not executed. Redo that work in smaller execute_python calls."
    ),
    StepSentence.OUTPUT_LIMIT_CODE: _SENTENCE.validate_python(
        "The previous reply was cut at the output limit and was not executed; the beginning of its code follows. Redo that work in smaller execute_python calls."
    ),
    StepSentence.ITEM_CEILING: _SENTENCE.validate_python(
        "The previous reply stopped because it hit the output-item ceiling, and it did not run. Continue the task."
    ),
    StepSentence.COMPRESSION_FORMAT: _SENTENCE.validate_python(
        "Compaction did not run. Submit exactly one execute_python call and "
        "no accompanying text. Its code must contain only one assignment "
        f"of a non-empty plain string literal to {COMPRESSION_OUTPUT_NAME!r}."
    ),
    StepSentence.COMPRESSION_NO_CALL: _SENTENCE.validate_python(
        "No code ran. Call execute_python once, with no accompanying text. "
        "Its code is exactly one assignment of a non-empty plain string "
        f"literal to {COMPRESSION_OUTPUT_NAME!r}."
    ),
    StepSentence.WRONG_TOOL: _SENTENCE.validate_python(
        "This tool call did not run. Use execute_python to execute Python code."
    ),
    StepSentence.EMPTY_CODE: _SENTENCE.validate_python(
        "The execute_python call did not run because code must be a non-empty string. Supply Python code in the code argument."
    ),
    StepSentence.COMPRESSION_CODE: _SENTENCE.validate_python(
        "This submission was rejected before execution. The code must be "
        "exactly one assignment of a non-empty plain string literal to "
        f"{COMPRESSION_OUTPUT_NAME!r}, with no other statement or call."
    ),
    StepSentence.COMPRESSION_RESULT: _SENTENCE.validate_python(
        "Compression must yield one non-empty string. The submitted code "
        "must make no calls. The native execute_python wrapper is still required."
    ),
    StepSentence.COMPRESSION_EMPTY: _SENTENCE.validate_python(
        "The compression returned no compacted text, so nothing was replaced and the compacted range is unchanged."
    ),
    StepSentence.COMPRESSION_SOURCE_CHANGED: _SENTENCE.validate_python(
        "The planned compression source changed before the result was recorded. The current history was kept."
    ),
    StepSentence.COMPRESSION_NOT_SHORTER: _SENTENCE.validate_python(
        "The compression did not shorten {target}: it was {before} characters and would have been {after}. Nothing was replaced and the compacted range is unchanged."
    ),
    StepSentence.PROVIDER_TIMEOUT: _SENTENCE.validate_python(
        "The model request timed out."
    ),
    StepSentence.PROVIDER_TIMEOUT_ATTEMPTS: _SENTENCE.validate_python(
        "The model request timed out after {attempts} attempts."
    ),
    StepSentence.PROVIDER_UNREACHABLE: _SENTENCE.validate_python(
        "Could not reach the model."
    ),
    StepSentence.PROVIDER_UNREACHABLE_ATTEMPTS: _SENTENCE.validate_python(
        "Could not reach the model after {attempts} attempts."
    ),
    StepSentence.PROVIDER_CREDENTIALS: _SENTENCE.validate_python(
        "The model provider rejected the credentials. Check this model's API key or login in Settings, then try again."
    ),
    StepSentence.PROVIDER_NO_EXECUTABLE: _SENTENCE.validate_python(
        "The model did not return executable Python."
    ),
    StepSentence.PROVIDER_FAILED: _SENTENCE.validate_python(
        "The model request failed."
    ),
    StepSentence.PROVIDER_FAILED_ATTEMPTS: _SENTENCE.validate_python(
        "The model request failed after {attempts} attempts."
    ),
    StepSentence.PROVIDER_OVERFLOW: _SENTENCE.validate_python(
        "The request exceeded the model's context window"
    ),
    StepSentence.PROVIDER_RETRIED: _SENTENCE.validate_python(
        ", after {attempts} attempts"
    ),
    StepSentence.PROVIDER_UPSTREAM: _SENTENCE.validate_python(
        " The provider said: {said}"
    ),
    StepSentence.PROVIDER_FAILURE: _SENTENCE.validate_python(
        "{lead} ({classified}{retried}).{said}"
    ),
}


def step_sentence(kind: StepSentence, **values: str | int) -> AgentSentence:
    """Render and validate the selected statement at its producing boundary."""

    return _SENTENCE.validate_python(_SENTENCES[kind].format(**values))


def provider_failure_class_sentence(error: ProviderError) -> str:
    """The class of a provider failure, as the log, the Dashboard and a Run say it.

    It quotes nothing the provider sent. What the provider said is stated to
    the Agent beside it, by `provider_failure_statement`.
    """

    attempts = error.context.get("retry_attempts")
    exhausted = bool(error.context.get("retry_exhausted"))
    if error.code is ProviderErrorCode.TIMEOUT:
        if exhausted and attempts is not None:
            return step_sentence(
                StepSentence.PROVIDER_TIMEOUT_ATTEMPTS, attempts=str(attempts)
            )
        return step_sentence(StepSentence.PROVIDER_TIMEOUT)
    if error.code is ProviderErrorCode.TRANSPORT_FAILED:
        if exhausted and attempts is not None:
            return step_sentence(
                StepSentence.PROVIDER_UNREACHABLE_ATTEMPTS, attempts=str(attempts)
            )
        return step_sentence(StepSentence.PROVIDER_UNREACHABLE)
    if error.code is ProviderErrorCode.AUTHENTICATION_FAILED:
        return step_sentence(StepSentence.PROVIDER_CREDENTIALS)
    if (
        error.code is ProviderErrorCode.INVALID_RESPONSE
        and error.context.get("completion_shape") == "no_call"
    ):
        return step_sentence(StepSentence.PROVIDER_NO_EXECUTABLE)
    if exhausted and attempts is not None:
        return step_sentence(
            StepSentence.PROVIDER_FAILED_ATTEMPTS, attempts=str(attempts)
        )
    return step_sentence(StepSentence.PROVIDER_FAILED)


def _stated_upstream_error(error: ProviderError) -> UpstreamErrorText | None:
    """What the provider answered, when its adapter stated it."""

    stated = error.context.get(UPSTREAM_ERROR_KEY)
    if not isinstance(stated, dict):
        return None
    return UpstreamErrorText.model_validate(stated)


def provider_failure_statement(error: ProviderError, class_sentence: str) -> str:
    """What a failed model request states to the Agent and to a parent Task.

    The category and code, the attempts when it was retried, and the
    provider's own error text under the one bound and mask its adapter
    applied. A context overflow says that it is one.
    """

    classified = f"{error.category.value}/{error.code.value}"
    lead = (
        step_sentence(StepSentence.PROVIDER_OVERFLOW)
        if error.code is ProviderErrorCode.CONTEXT_OVERFLOW
        else class_sentence.rstrip(".")
    )
    attempts = error.context.get("retry_attempts")
    retried = (
        step_sentence(StepSentence.PROVIDER_RETRIED, attempts=str(attempts))
        if error.context.get("retry_exhausted") and attempts is not None
        else ""
    )
    upstream = _stated_upstream_error(error)
    said = (
        ""
        if upstream is None
        else " "
        + step_sentence(StepSentence.PROVIDER_UPSTREAM, said=upstream.as_sentence())
    )
    return step_sentence(
        StepSentence.PROVIDER_FAILURE,
        lead=lead,
        classified=classified,
        retried=retried,
        said=said,
    )
