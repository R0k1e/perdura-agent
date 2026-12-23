"""The model-facing request contract for one native CodeRun submission."""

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
            "to `wait` seconds (default 30) for the result; a CodeRun still "
            "running then continues in the background, uninterrupted, and "
            "its result arrives later as a new input."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The complete executable Python body.",
                },
                "title": {
                    "type": "string",
                    "description": "A short name for this CodeRun.",
                },
                "wait": {
                    "type": "number",
                    "description": "Seconds to wait for the result inline (0-600).",
                },
                "background": {
                    "type": "boolean",
                    "description": "Return at once and run in the background.",
                },
                "notify": {
                    "type": "string",
                    "enum": ["always", "on_failure", "never"],
                    "description": "When a background result becomes a new input.",
                },
                "cancel": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "CodeRun ids (r_...) of this Agent to cancel before this "
                        "code runs. Each gets CancelledError; the others keep "
                        "running. When you only cancel, the code can be `None`."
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
            "required": ["code"],
            "additionalProperties": False,
        },
    }


def code_tool_request_kwargs() -> dict[str, list[dict[str, object]]]:
    """Offer the native code tool with ordinary provider tool selection."""
    return {"tools": [_code_tool()]}


__all__ = ["CODE_TOOL_NAME", "code_tool_request_kwargs"]
