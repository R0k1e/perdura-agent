"""The one authority for cutting Agent-visible text and marking what was left out."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum


class Keep(StrEnum):
    """Which ends of a long text ``fold_text`` keeps."""

    BOTH = "both"
    START = "start"
    END = "end"


class ClipSide(StrEnum):
    """Which side of a one-line field ``clip_cell`` keeps."""

    START = "start"
    END = "end"


class RecoveryKind(StrEnum):
    """Which of the three recovery phrases an omission mark used."""

    PLACE = "place"
    NEXT = "next"
    NONE = "none"


@dataclass(frozen=True)
class FoldedText:
    """One bounded window on text that is longer, or the text when it fits."""

    text: str
    total_characters: int
    omitted_characters: int


@dataclass(frozen=True)
class TextPage:
    """One contiguous, lossless page of a text-like source."""

    text: str
    offset: int
    limit: int
    total: int
    truncated: bool
    next_offset: int | None


@dataclass(frozen=True)
class Omission:
    """What one omission line or comment stated."""

    count: int
    things: str
    recovery: RecoveryKind
    where: str
    target: str | None = None


# How much observation text one Step may carry: stdout and every show
# together.  Stated once here; the observation section and the show window
# budget read it, so changing it changes both.
OBSERVATION_TEXT_CHAR_LIMIT = 32_000

# What one show block needs beside its window text: its label, its trailer
# and the observation section header.  A window that fits
# SHOW_TEXT_WINDOW_CHARS therefore still fits the section whole once it is
# labelled, which is what lets a displayed window be shown whole or not at
# all.
SHOW_LABEL_RESERVE_CHARS = 2_000

# The character budget one text window is built to, so a window the model is
# shown is never cut a second time on its way to the model.
SHOW_TEXT_WINDOW_CHARS = OBSERVATION_TEXT_CHAR_LIMIT - SHOW_LABEL_RESERVE_CHARS

# How much of one Mailbox item's gist is shown.  Stated once here: the Mailbox
# renderer folds a longer gist by this number, and a producer whose item is
# runtime-authored spends its own budget against the same number so that its
# item is never folded.
MAILBOX_ITEM_TEXT_CHAR_LIMIT = 4_096

CELL_MARK = "…"
NOT_RECOVERABLE = "not recoverable"

_WHOLE_AT_PREFIX = "whole at "
_NEXT_PREFIX = "next: "
_OMISSION_LINE = re.compile(r"^── (?P<count>\d+) characters omitted; (?P<where>.+) ──$")
_OMISSION_COMMENT = re.compile(
    r"^# (?P<count>\d+) (?P<things>.+?) omitted; (?P<where>.+)$"
)


def whole_at(place: str) -> str:
    """The recovery phrase that names where the rest of a cut value is."""

    return f"{_WHOLE_AT_PREFIX}{place}"


def next_call(call: str) -> str:
    """The recovery phrase that names the call that continues a cut value."""

    return f"{_NEXT_PREFIX}{call}"


def omission_line(n: int, where: str) -> str:
    """The M1 mark: a line standing where omitted characters were."""

    _require_count(n)
    _require_where(where)
    return f"── {n} characters omitted; {where} ──"


def omission_comment(n: int, things: str, where: str) -> str:
    """The M2 mark: a comment counting what a rendered section left out."""

    _require_count(n)
    if not things or things != things.strip() or " omitted; " in things:
        raise ValueError(
            "omission_comment: things must be a non-empty noun the section uses; "
            f"things={things!r}"
        )
    _require_where(where)
    return f"# {n} {things} omitted; {where}"


def fold_text(text: str, *, limit: int, keep: Keep, where: str) -> FoldedText:
    """Keep both ends, the start, or the end of *text* and put one M1 where the rest was."""

    if limit < 1:
        raise ValueError(f"fold_text: limit must be >= 1, got {limit}")
    if keep not in Keep:
        raise ValueError(f"fold_text: keep must be both, start or end; keep={keep!r}")
    _require_where(where)
    total = len(text)
    if total <= limit:
        return FoldedText(text=text, total_characters=total, omitted_characters=0)
    omitted = total - limit
    marker = omission_line(omitted, where)
    if keep == Keep.BOTH:
        head = limit // 2
        tail = limit - head
        folded = f"{text[:head]}\n\n{marker}\n\n{text[-tail:]}"
    elif keep == Keep.START:
        folded = f"{text[:limit]}\n\n{marker}"
    else:
        folded = f"{marker}\n\n{text[-limit:]}"
    return FoldedText(text=folded, total_characters=total, omitted_characters=omitted)


def clip_cell(
    text: str, limit: int, *, side: ClipSide = ClipSide.START, at_word: bool = False
) -> str:
    """Keep one side of a one-line field and mark the cut with ``…``."""

    if limit < 1:
        raise ValueError(f"clip_cell: limit must be >= 1, got {limit}")
    if side not in ClipSide:
        raise ValueError(f"clip_cell: side must be start or end; side={side!r}")
    if len(text) <= limit:
        return text
    if limit == 1:
        return CELL_MARK
    kept = limit - len(CELL_MARK)
    if side == ClipSide.END:
        return f"{CELL_MARK}{text[-kept:]}"
    head = text[:kept]
    if at_word:
        head = _clip_at_word(text, kept)
    return f"{head}{CELL_MARK}"


def clip_list(items: Sequence[object], count: int) -> str:
    """Join the first *count* items and mark how many were left out."""

    if count < 0:
        raise ValueError(f"clip_list: count must be >= 0, got {count}")
    rendered = [str(item) for item in items]
    if len(rendered) <= count:
        return ", ".join(rendered)
    omitted = len(rendered) - count
    kept = rendered[:count]
    mark = f"{CELL_MARK} ({omitted} more)"
    if not kept:
        return mark
    return f"{', '.join(kept)}, {mark}"


def keep_rows(rows: Sequence[str], *, char_limit: int) -> tuple[list[str], int]:
    """The complete rows that fit *char_limit* characters, and how many did not."""

    if char_limit < 0:
        raise ValueError(f"keep_rows: char_limit must be >= 0, got {char_limit}")
    selected: list[str] = []
    used = 0
    for row in rows:
        separator = 1 if selected else 0
        size = separator + len(row)
        if used + size > char_limit:
            return selected, len(rows) - len(selected)
        selected.append(row)
        used += size
    return selected, 0


def page_text(
    text: str,
    *,
    offset: int = 0,
    limit: int | None = None,
) -> TextPage:
    """Return one contiguous page of *text* without inserting marker text.

    ``offset`` is a zero-based character position. The requested limit is
    bounded by the shared show budget so a page can be emitted whole by the
    observation renderer; ``TextPage.limit`` reports that effective limit.
    """

    if offset < 0:
        raise ValueError(f"text page offset must be >= 0, got {offset}")
    if limit is not None and limit < 1:
        raise ValueError(f"text page limit must be >= 1, got {limit}")
    effective_limit = (
        SHOW_TEXT_WINDOW_CHARS if limit is None else min(limit, SHOW_TEXT_WINDOW_CHARS)
    )
    end = min(len(text), offset + effective_limit)
    page = text[offset:end]
    truncated = end < len(text)
    if truncated:
        newline = page.rfind("\n")
        if newline >= 0:
            page = page[: newline + 1]
            end = offset + len(page)
    return TextPage(
        text=page,
        offset=offset,
        limit=effective_limit,
        total=len(text),
        truncated=truncated,
        next_offset=end if truncated else None,
    )


def read_omission(line: str) -> Omission | None:
    """Parse one M1 or M2 line into its count, noun and recovery; else ``None``."""

    stripped = line.strip()
    matched = _OMISSION_LINE.fullmatch(stripped)
    things = "characters"
    if matched is None:
        matched = _OMISSION_COMMENT.fullmatch(stripped)
        if matched is None:
            return None
        things = matched.group("things")
    where = matched.group("where")
    parsed = _parse_where(where)
    if parsed is None:
        return None
    recovery, target = parsed
    return Omission(
        count=int(matched.group("count")),
        things=things,
        recovery=recovery,
        where=where,
        target=target,
    )


def _parse_where(where: str) -> tuple[RecoveryKind, str | None] | None:
    if where == NOT_RECOVERABLE:
        return RecoveryKind.NONE, None
    if where.startswith(_WHOLE_AT_PREFIX) and where != _WHOLE_AT_PREFIX:
        return RecoveryKind.PLACE, where.removeprefix(_WHOLE_AT_PREFIX)
    if where.startswith(_NEXT_PREFIX) and where != _NEXT_PREFIX:
        return RecoveryKind.NEXT, where.removeprefix(_NEXT_PREFIX)
    return None


def _require_where(where: str) -> None:
    if _parse_where(where) is None:
        raise ValueError(
            "cut recovery must be whole at a place, next: a call, or "
            f"not recoverable; where={where!r}"
        )


def _require_count(n: int) -> None:
    if n < 0:
        raise ValueError(f"omission count must be >= 0, got {n}")


def _clip_at_word(text: str, kept: int) -> str:
    head = text[:kept]
    if kept < len(text) and text[kept] != " ":
        boundary = head.rfind(" ")
        if boundary > 0:
            head = head[:boundary]
    clipped = head.rstrip(" ,;:")
    return clipped or text[:kept]


__all__ = [
    "CELL_MARK",
    "MAILBOX_ITEM_TEXT_CHAR_LIMIT",
    "NOT_RECOVERABLE",
    "OBSERVATION_TEXT_CHAR_LIMIT",
    "SHOW_LABEL_RESERVE_CHARS",
    "SHOW_TEXT_WINDOW_CHARS",
    "ClipSide",
    "FoldedText",
    "Keep",
    "Omission",
    "RecoveryKind",
    "TextPage",
    "clip_cell",
    "clip_list",
    "fold_text",
    "keep_rows",
    "next_call",
    "omission_comment",
    "omission_line",
    "page_text",
    "read_omission",
    "whole_at",
]
