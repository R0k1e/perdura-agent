"""What a conclusion rests on, answered from the Context's own records.

A settled Operation records which version of which source it read. Everything
else that rests on a source reaches it through those records: a CodeRun through
the Operations it made, a context entry through the reads it carries or the
CodeRun it cites, and a completed WorkItem through the reads its completion
named.
"""

from __future__ import annotations

from perdura.kernel.context.context_sections import ContextEntry, ContextSections


class SourceNotRecorded(Exception):
    """A reference names nothing whose version this Context recorded."""

    def __init__(self, reference: str, sentence: str) -> None:
        self.reference = reference
        self.agent_sentence = sentence
        super().__init__(sentence)


def is_path(source: str) -> bool:
    return source.startswith("/")


def is_url(source: str) -> bool:
    return "://" in source


def maintained_entries(sections: ContextSections) -> tuple[ContextEntry, ...]:
    """The entries a Maintenance inference edits, without the code it ran."""

    staged = sections.head.maintenance
    source = sections if staged is None else staged
    return tuple(
        entry
        for entry in (*source.standing, *source.history, *source.tail)
        if entry.kind != "code"
    )


__all__ = [
    "SourceNotRecorded",
    "is_path",
    "is_url",
    "maintained_entries",
]
