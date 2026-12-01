"""The beginning of the code an execute_python reply carried when the output
limit cut it off. It is shown to the Agent and never run."""

from __future__ import annotations

import json
import re

from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.execution.step_decision import (
    EXECUTE_PYTHON_TOOL_NAME,
    executed_call,
)
from perdura.primitive.text import NOT_RECOVERABLE, Keep, fold_text

# A cut reply can be as long as the model's whole output budget; the Agent
# needs its beginning to recognise the work, not the work again.
OUTPUT_LIMIT_EXCERPT_CHARS = 4_000

_CODE_STRING_OPEN = re.compile(r'^\s*\{\s*"code"\s*:\s*"')
_JSON_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
    '"': '"',
    "\\": "\\",
    "/": "/",
}


def salvage_output_limit_code(completion: ModelCompletion) -> str:
    """The bounded beginning of the cut code, or empty when the reply carried
    no execute_python code."""

    call = executed_call(completion)
    if call is not None:
        if call.name != EXECUTE_PYTHON_TOOL_NAME:
            return ""
        code = call.arguments.get("code")
    else:
        code = _cut_code_string(completion.content)
    if not isinstance(code, str):
        return ""
    return _excerpt(code)


def _excerpt(code: str) -> str:
    return fold_text(
        code, limit=OUTPUT_LIMIT_EXCERPT_CHARS, keep=Keep.START, where=NOT_RECOVERABLE
    ).text


def _cut_code_string(text: str) -> str | None:
    """The `code` string of raw execute_python arguments, read leniently:
    whole when the object closed, else as far as the cut string reached."""

    match = _CODE_STRING_OPEN.match(text)
    if match is None:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return _decode_json_string_prefix(text[match.end() :])
    code = parsed.get("code") if isinstance(parsed, dict) else None
    return code if isinstance(code, str) else None


def _decode_json_string_prefix(raw: str) -> str:
    """A JSON string body decoded up to its closing quote or the cut, whichever
    comes first; an escape the cut split is dropped."""

    characters: list[str] = []
    index = 0
    while index < len(raw):
        character = raw[index]
        if character == '"':
            break
        if character != "\\":
            characters.append(character)
            index += 1
            continue
        marker = raw[index + 1 : index + 2]
        if marker == "u":
            decoded, index = _decode_unicode_escape(raw, index)
            if decoded is None:
                break
            characters.append(decoded)
            continue
        mapped = _JSON_ESCAPES.get(marker)
        if mapped is None:
            break
        characters.append(mapped)
        index += 2
    return "".join(characters)


def _decode_unicode_escape(raw: str, index: int) -> tuple[str | None, int]:
    digits = raw[index + 2 : index + 6]
    if len(digits) < 4:
        return None, index
    try:
        code_point = int(digits, 16)
    except ValueError:
        return None, index
    following = index + 6
    if 0xD800 <= code_point < 0xDC00 and raw[following : following + 2] == "\\u":
        low_digits = raw[following + 2 : following + 6]
        try:
            low = int(low_digits, 16) if len(low_digits) == 4 else -1
        except ValueError:
            low = -1
        if 0xDC00 <= low < 0xE000:
            combined = 0x10000 + ((code_point - 0xD800) << 10) + (low - 0xDC00)
            return chr(combined), following + 6
    if 0xD800 <= code_point < 0xE000:
        # A lone surrogate, or a pair the cut split: not a character.
        return None, index
    return chr(code_point), following
