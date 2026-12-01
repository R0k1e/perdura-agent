"""Pure autonomous Code History prompt and executable-output validation."""

from __future__ import annotations

import ast

COMPRESSION_OUTPUT_NAME = "compressed_code_history"

COMPRESSION_CODE_ERROR_LOCATION = "LiveAgentStepExecution.run.validate_compression"
COMPRESSION_RESULT_ERROR_LOCATION = "LiveAgentStepExecution.run.compression_result"


def code_history_compression_text(canonical_code: str) -> str:
    """Validate the single assignment and append a private result extraction."""
    try:
        module = ast.parse(canonical_code, mode="exec")
    except SyntaxError as error:
        raise ValueError(
            "canonicalize_code_history_compression_code: invalid Python; "
            f"line={error.lineno!r} reason={error.msg!r}"
        ) from error
    if len(module.body) != 1 or not isinstance(module.body[0], ast.Assign):
        raise ValueError(
            "canonicalize_code_history_compression_code: expected exactly one assignment "
            f"to {COMPRESSION_OUTPUT_NAME}"
        )
    assignment = module.body[0]
    if (
        len(assignment.targets) != 1
        or not isinstance(assignment.targets[0], ast.Name)
        or assignment.targets[0].id != COMPRESSION_OUTPUT_NAME
    ):
        raise ValueError(
            "canonicalize_code_history_compression_code: the sole target must be "
            f"{COMPRESSION_OUTPUT_NAME}"
        )
    value = assignment.value
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        raise ValueError(
            "canonicalize_code_history_compression_code: "
            f"{COMPRESSION_OUTPUT_NAME} must "
            "be assigned one plain string literal"
        )
    compacted_text = value.value
    if compacted_text.strip() == "":
        raise ValueError(
            "canonicalize_code_history_compression_code: "
            f"{COMPRESSION_OUTPUT_NAME} must "
            "be non-empty"
        )
    return compacted_text


def canonicalize_code_history_compression_code(canonical_code: str) -> str:
    """Validate the result without creating any namespace binding."""
    return f"return({code_history_compression_text(canonical_code)!r})"


__all__ = [
    "COMPRESSION_CODE_ERROR_LOCATION",
    "COMPRESSION_OUTPUT_NAME",
    "COMPRESSION_RESULT_ERROR_LOCATION",
    "canonicalize_code_history_compression_code",
    "code_history_compression_text",
]
