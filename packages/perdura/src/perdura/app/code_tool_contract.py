"""The model-facing request contract for one native CodeRun submission."""

from perdura.abi.plugin.provider import (
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    NativeToolChoicePolicy,
)

CODE_TOOL_NAME = "code"


def _code_tool() -> dict[str, object]:
    """The code tool: run Python like a shell command, inside a wait window."""

    return {
        "type": "function",
        "name": CODE_TOOL_NAME,
        "description": (
            "Run Python in this Agent's resident interpreter. CodeRuns run "
            "concurrently and share one global namespace; top-level await "
            "works and the last expression is the result. The call waits up "
            "to `wait` seconds for the result; a CodeRun still running then "
            "continues uninterrupted, and its result arrives later as a new "
            "input."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": (
                        "The complete executable Python body; may be omitted "
                        "when cancel is given."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": (
                        "A short name for this CodeRun, in the person's language."
                    ),
                },
                "wait": {
                    "type": "number",
                    "description": (
                        "Seconds to wait inline (0-600, default 30); 0 returns at once."
                    ),
                },
                "notify": {
                    "type": "string",
                    "enum": ["always", "on_failure", "never"],
                    "description": (
                        "When a background result becomes a new input. It also "
                        "holds for calls the code leaves running, such as a "
                        "shell command: with never, no end of them is told."
                    ),
                },
                "cancel": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "CodeRun ids (r_...) to cancel before this code runs; "
                        "each gets CancelledError."
                    ),
                },
                "progress_reminder": {
                    "type": "number",
                    "description": (
                        "Seconds until the first still-running reminder; each "
                        "next one doubles. 0 turns reminders off."
                    ),
                },
            },
            # No field is required: a call that only cancels omits code, and
            # a call with neither is refused with a sentence that says so.
            "additionalProperties": False,
        },
    }


def code_tools() -> list[dict[str, object]]:
    """The tools an inference offers: the code tool alone."""
    return [_code_tool()]


def code_tool_request_kwargs() -> dict[str, object]:
    """Offer the native code tool, one call per answer."""
    return {
        "tools": code_tools(),
        NATIVE_TOOL_CHOICE_POLICY_KEY: NativeToolChoicePolicy.SINGLE,
    }


__all__ = ["CODE_TOOL_NAME", "code_tool_request_kwargs", "code_tools"]
