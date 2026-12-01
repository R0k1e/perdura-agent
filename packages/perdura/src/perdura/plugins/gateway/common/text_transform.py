"""Single-authority outbound text pipeline for IM gateway adapters.

Each platform caps message length differently and some need markdown-aware
reflow before chunking. This module is the one place those strategies live so
adapters delegate instead of each carrying its own copy.

Two strategies:
  - ``chunk_text``        — hard fixed-width slicing (Telegram: byte/char limit,
                            no structural awareness).
  - ``split_markdown``    — code-fence-aware line splitting that never severs a
                            fenced block across chunks (WeChat).
  - ``reflow_markdown``   — per-line wrap of plain prose to a copy-friendly width
                            while leaving fenced/structured lines untouched
                            (WeChat).
"""

from __future__ import annotations

import textwrap


def chunk_text(text: str, max_chars: int) -> list[str]:
    """Slice *text* into <= *max_chars* pieces with no structural awareness.

    Returns ``[]`` for empty text so callers can distinguish "nothing to send".
    """
    if max_chars <= 0:
        raise ValueError(f"chunk_text: max_chars must be positive, got {max_chars}")
    if not text:
        return []
    return [text[index : index + max_chars] for index in range(0, len(text), max_chars)]


def is_structured_line(line: str) -> bool:
    """True when *line* is a markdown structural element that must not be reflowed."""
    stripped_line = line.strip()
    return (
        stripped_line.startswith("|")
        or stripped_line.startswith("#")
        or stripped_line.startswith("- ")
        or stripped_line.startswith("* ")
        or stripped_line.startswith("> ")
    )


def wrap_plain_line(line: str, line_width: int) -> list[str]:
    """Wrap a single plain-prose line to *line_width*, preserving long tokens."""
    if line_width <= 0:
        raise ValueError(
            f"wrap_plain_line: line_width must be positive, got {line_width}"
        )
    if len(line) <= line_width:
        return [line]
    return textwrap.wrap(
        line,
        width=line_width,
        break_long_words=False,
        break_on_hyphens=False,
    )


def reflow_markdown(content: str, line_width: int) -> str:
    """Reflow plain prose lines to *line_width*; leave fenced/structured lines as-is."""
    lines: list[str] = []
    in_code_fence = False
    for line in content.splitlines():
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            lines.append(line)
            continue
        if in_code_fence or is_structured_line(line):
            lines.append(line)
            continue
        lines.extend(wrap_plain_line(line, line_width))
    return "\n".join(lines).strip()


def split_markdown(content: str, max_chars: int) -> list[str]:
    """Split *content* into <= *max_chars* chunks without severing a code fence.

    A fenced block is kept whole even when it overflows *max_chars*; structural
    integrity wins over the soft length cap (the platform tolerates the rare
    oversize fenced chunk far better than a broken fence).
    """
    if max_chars <= 0:
        raise ValueError(f"split_markdown: max_chars must be positive, got {max_chars}")
    chunks: list[str] = []
    current_lines: list[str] = []
    current_length = 0
    in_code_fence = False
    for line in content.splitlines():
        line_length = len(line) + 1
        starts_fence = line.strip().startswith("```")
        would_overflow = (
            bool(current_lines) and current_length + line_length > max_chars
        )
        if would_overflow and not in_code_fence:
            chunks.append("\n".join(current_lines).strip())
            current_lines = []
            current_length = 0
        current_lines.append(line)
        current_length += line_length
        if starts_fence:
            in_code_fence = not in_code_fence
    if current_lines:
        chunks.append("\n".join(current_lines).strip())
    return [chunk for chunk in chunks if chunk]


__all__ = [
    "chunk_text",
    "is_structured_line",
    "reflow_markdown",
    "split_markdown",
    "wrap_plain_line",
]
