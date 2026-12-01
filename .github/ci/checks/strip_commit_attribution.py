#!/usr/bin/env python3
"""Strip AI attribution trailers from commit messages (commit-msg gate).

The Claude Code auto co-author feature is disabled globally
(``includeCoAuthoredBy: false``), but that only blocks the harness from
appending trailers -- it cannot stop a model from typing them into the
``git commit -m`` body itself. This hook removes such lines mechanically so a
single authority (the human committer) is recorded, regardless of which agent
or model produced the commit.

Usage (invoked by pre-commit at the ``commit-msg`` stage):
    strip_commit_attribution.py <commit-msg-file>
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Lines matching any of these (case-insensitive, leading whitespace tolerated)
# are dropped. Covers the co-author trailer plus the "Generated with" /
# robot-emoji attribution some models append.
_BANNED_LINE = re.compile(
    r"^\s*(?:"
    r"co-authored-by:\s*.*(?:claude|anthropic|noreply@anthropic\.com).*"
    r"|(?:🤖\s*)?generated with\s*\[?claude.*"
    r"|🤖\s*generated.*"
    r")\s*$",
    re.IGNORECASE,
)


def strip_attribution(message: str) -> str:
    kept_lines = [line for line in message.splitlines() if not _BANNED_LINE.match(line)]
    body = "\n".join(kept_lines).rstrip()
    return f"{body}\n" if body else ""


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        program = Path(argv[0]).name if argv else "strip_commit_attribution.py"
        print(
            f"{program}: expected exactly 1 argument (commit-msg file path), "
            f"got {len(argv) - 1}",
            file=sys.stderr,
        )
        return 2

    msg_path = Path(argv[1])
    if not msg_path.is_file():
        print(
            f"strip_commit_attribution: commit-msg file not found: {msg_path}",
            file=sys.stderr,
        )
        return 2

    original = msg_path.read_text(encoding="utf-8")
    cleaned = strip_attribution(original)
    if cleaned != original:
        msg_path.write_text(cleaned, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
