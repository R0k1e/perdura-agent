"""An entry of the context, kept within its bound by the one place that builds it.

The product accepts work, messages and code longer than an entry holds. An
entry is a view of them: it shows a long part shortened, and the mark names the
call that reads the whole.
"""

from __future__ import annotations

from perdura.kernel.context.context_sections import ENTRY_TEXT_CHARS, ContextEntry
from perdura.primitive.text import (
    Keep,
    fold_text,
    next_call,
    omission_line,
    whole_at,
)


def read_whole(record_id: object) -> str:
    """The call by which an Agent reads a record of its Context whole."""

    return next_call(f"await me.history(refs=[{str(record_id)!r}])")


def entry_showing(
    entry_id: str,
    kind: str,
    *parts: str,
    sources: tuple[str, ...] = (),
    limit: int = ENTRY_TEXT_CHARS,
    whole: str | None = None,
) -> ContextEntry:
    """The entry whose text is these parts, one after the other.

    `whole` says where a shortened part is read; without it the first source
    does.
    """

    where = whole or (read_whole(sources[0]) if sources else whole_at("its name"))
    return ContextEntry(
        id=entry_id,
        kind=kind,
        text=_within(parts, limit, where),
        sources=sources,
    )


def _within(parts: tuple[str, ...], limit: int, where: str) -> str:
    """The parts as they are if they fit, else each longer than its share folded.

    What the short parts leave goes to the long ones.
    """

    total = sum(map(len, parts))
    if total <= limit:
        return "".join(parts)
    mark = len(f"\n\n{omission_line(total, where)}")
    room = limit - mark * len(parts)
    share = 1
    for index, length in enumerate(sorted(map(len, parts))):
        share = max(1, room // (len(parts) - index))
        if length > share:
            break
        room -= length
    return "".join(
        fold_text(part, limit=share, keep=Keep.START, where=where).text
        for part in parts
    )


__all__ = ["entry_showing", "read_whole"]
