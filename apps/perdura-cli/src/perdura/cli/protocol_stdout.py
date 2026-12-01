"""Reserve structured CLI output while dependency diagnostics use stderr."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from typing import TextIO

_protocol_stream: ContextVar[TextIO | None] = ContextVar(
    "cli_protocol_stdout", default=None
)


@contextmanager
def reserve_protocol_stdout() -> Iterator[TextIO]:
    """Reserve this invocation's stdout, joining an enclosing reservation."""
    enclosing_stream = _protocol_stream.get()
    if enclosing_stream is not None:
        yield enclosing_stream
        return
    stream = sys.stdout
    token = _protocol_stream.set(stream)
    try:
        with redirect_stdout(sys.stderr):
            yield stream
    finally:
        _protocol_stream.reset(token)


def protocol_stdout() -> TextIO:
    """Return the invocation's result stream, or ordinary stdout outside it."""
    reserved_stream = _protocol_stream.get()
    return sys.stdout if reserved_stream is None else reserved_stream


__all__ = ["protocol_stdout", "reserve_protocol_stdout"]
