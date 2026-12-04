"""Enforce Perdura-specific toolchain policies on Agent Bash commands.

The installed Signetum Skill owns generic command safety. This hook reads one
JSON payload from standard input and classifies project-specific commands only;
it never executes the represented command or inspects repository state.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping

_FORBIDDEN: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"\buv\s+run\b[^\n;&|]*\b(?:python\s+-m\s+)?pytest\b",
            re.IGNORECASE,
        ),
        "direct pytest",
        "use test_gate.py targeted or changed",
    ),
    (
        re.compile(r"(?:^|[;&|]\s*)pytest\b", re.IGNORECASE),
        "direct pytest",
        "use test_gate.py targeted or changed",
    ),
    (
        re.compile(
            r"\b(?:find|du)\b[^\n;&|]*\s(?:/(?:\s|$)|~(?:/|\s|$)|"
            r"\.\s|\$HOME\b|"
            r"/Users(?:/|\s|$)|/workspace(?:/|\s|$)|"
            r"/private/var/folders(?:/|\s|$)|"
            r"[^\s/]+/pytest-of-[^\s/]*)",
            re.IGNORECASE,
        ),
        "broad filesystem scan",
        "inspect an exact owned subtree or use the operating-system storage UI",
    ),
    (
        re.compile(
            r"\buv\b[^\n;&|]*--(?:refresh(?:-package)?|reinstall(?:-package)?)\b",
            re.IGNORECASE,
        ),
        "environment refresh or reinstall bypass",
        "use just prepare or the approved Task seed",
    ),
)
_DIRECT_PYTHON = re.compile(
    r"(?:^|[;&|]\s*)(?:python(?:3(?:\.\d+)?)?|pip(?:3(?:\.\d+)?)?)\b"
)


def _command_from_payload(payload: object) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("command", "command_line"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    for key in ("tool_input", "input"):
        nested = payload.get(key)
        command = _command_from_payload(nested)
        if command is not None:
            return command
    return None


def classify(command: str) -> tuple[str, str] | None:
    for pattern, category, safe_owner in _FORBIDDEN:
        if pattern.search(command) is not None:
            return category, safe_owner
    if _DIRECT_PYTHON.search(command) is not None and "uv run" not in command:
        return "direct Python or pip", "run the command through uv"
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        print(
            f"location=check_agent_command cause=invalid Hook JSON context={error.msg}",
            file=sys.stderr,
        )
        return 2
    command = _command_from_payload(payload)
    if command is None:
        return 0
    violation = classify(command)
    if violation is None:
        return 0
    category, safe_owner = violation
    print(
        "location=check_agent_command "
        f"cause={category} is not allowed context=command={command!r} "
        f"expected={safe_owner}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
