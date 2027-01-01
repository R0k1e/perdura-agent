"""Entries of the context within the room a prompt has for them.

A Context may hold any number of open facts and notes. They stand in the prompt
beside the message to answer, so together they take a bounded part of it: the
short ones whole, the long ones shortened to one size, and what still finds no
room counted. In code the lists of ``me.context`` hold every entry whole.
"""

from collections import Counter
from itertools import zip_longest

from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.execution.current_state_rows import (
    CARD_KIND,
    INBOX_KIND,
    NEEDS_DECISION_KIND,
)
from perdura.primitive.text import Keep, fold_text, next_call, omission_comment

# What a long entry may keep: halved, so that one more open fact rarely
# rewrites the others.
_LARGEST_SHARE, _SMALLEST_SHARE = 128_000, 500
_OMITTED_KIND = "omitted"
_OMITTED_IDS_CHARS = 1_000
# Someone waits for the Agent on these.
_WAITING_KINDS = frozenset({INBOX_KIND, NEEDS_DECISION_KIND, CARD_KIND})


def _shares() -> tuple[int, ...]:
    shares = [_LARGEST_SHARE]
    while shares[-1] // 2 >= _SMALLEST_SHARE:
        shares.append(shares[-1] // 2)
    return tuple(shares)


_SHARES = _shares()


def _size(entries: tuple[ContextEntry, ...]) -> int:
    return sum(len(entry.id) + len(entry.text) + 4 for entry in entries)


def _shortened(entry: ContextEntry, share: int, place: str) -> ContextEntry:
    if len(entry.text) <= share:
        return entry
    text = fold_text(
        entry.text,
        limit=share,
        # What an entry says last is how far it is and what it waits for.
        keep=Keep.BOTH,
        where=next_call(f'[e for e in {place} if e["id"] == {entry.id!r}]'),
    ).text
    return (
        entry
        if len(text) >= len(entry.text)
        else entry.model_copy(update={"text": text})
    )


def _by_need(entries: tuple[ContextEntry, ...]) -> tuple[ContextEntry, ...]:
    """What waits for the Agent first, then the newest of each kind in turn."""

    kinds: dict[str, list[ContextEntry]] = {}
    for entry in reversed(entries):
        kinds.setdefault(entry.kind, []).append(entry)
    ordered = [
        entry
        for turn in zip_longest(*kinds.values())
        for entry in turn
        if entry is not None
    ]
    return tuple(sorted(ordered, key=lambda entry: entry.kind not in _WAITING_KINDS))


def _omitted(entries: tuple[ContextEntry, ...], place: str, room: int) -> ContextEntry:
    counts = Counter(entry.kind for entry in entries)
    lines = [
        omission_comment(
            len(entries),
            f"entries ({', '.join(f'{n} {kind}' for kind, n in counts.items())})",
            next_call(f'[(e["id"], e["text"][:200]) for e in {place}]'),
        )
    ]
    ids_room = min(_OMITTED_IDS_CHARS, room - len(lines[0]) - len(_OMITTED_KIND) - 7)
    named = ""
    for entry in entries:
        longer = f"{named}, {entry.id}" if named else entry.id
        if len(longer) > ids_room:
            break
        named = longer
    if named:
        lines.append(f"  {named}")
    return ContextEntry(id=_OMITTED_KIND, kind=_OMITTED_KIND, text="\n".join(lines))


def entries_within(
    entries: tuple[ContextEntry, ...], room: int | None, *, place: str
) -> tuple[ContextEntry, ...]:
    """These entries if they fit the room, else as much of each as fits.

    `place` is what holds them whole in code.
    """

    if not entries or room is None or _size(entries) <= room:
        return entries
    shortened = entries
    for share in _SHARES:
        shortened = tuple(_shortened(entry, share, place) for entry in entries)
        if _size(shortened) <= room:
            return shortened
    reserve = _size((_omitted(entries, place, room),))
    left = room
    kept: set[str] = set()
    for entry in _by_need(shortened):
        size = _size((entry,))
        if left - size < reserve:
            break
        left -= size
        kept.add(entry.id)
    return (
        *(entry for entry in shortened if entry.id in kept),
        _omitted(
            tuple(entry for entry in entries if entry.id not in kept), place, left
        ),
    )


__all__ = ["entries_within"]
