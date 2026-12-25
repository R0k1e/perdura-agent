"""Continuation guidance for a truncated show observation."""

from __future__ import annotations


def truncated_show_guide(*, truncated: bool, file: bool) -> tuple[str, ...]:
    if not truncated:
        return ()
    continuation = (
        "show(path=..., offset=next_offset)"
        if file
        else "show(value, offset=next_offset)"
    )
    subject = "file" if file else "value"
    return (
        f"This show contains only part of the {subject}: characters from offset "
        "up to next_offset. next_offset is the first character after this part; "
        f"total is the whole {subject}'s length. Continue with {continuation}.",
    )


__all__ = ["truncated_show_guide"]
