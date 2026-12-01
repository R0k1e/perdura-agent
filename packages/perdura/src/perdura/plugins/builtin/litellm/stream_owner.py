"""Ownership of SDK stream response holders across inference and search."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager

import anyio
from loguru import logger
from perdura.plugins.builtin.litellm.sdk import litellm

# litellm raises this at the end of an OpenAI chat stream that carried chunks
# but no finish_reason: a gateway that ends with `[DONE]` or a plain close
# without one. litellm 1.100.4 closed such a stream with a synthetic "stop".
# The error type does not separate it from other mid-stream failures, so the
# message of the wrapped error is the one signal that does.
_STREAM_ENDED_WITHOUT_FINISH_REASON = "Stream ended before a finish_reason"


def _is_stream_end_without_finish_reason(error: Exception) -> bool:
    if not isinstance(error, litellm.exceptions.MidStreamFallbackError):
        return False
    original = error.original_exception
    return (
        not error.is_pre_first_chunk
        and isinstance(original, litellm.APIConnectionError)
        and _STREAM_ENDED_WITHOUT_FINISH_REASON in str(original)
    )


async def end_stream_without_finish_reason(
    stream: AsyncIterable[object],
) -> AsyncIterator[object]:
    """Iterate a litellm stream; a stream that delivered chunks and then ended
    without a finish_reason is a completed stream.

    An error before the first chunk, a transport failure and an HTTP error
    keep their own classification.
    """
    try:
        async for event in stream:
            yield event
    except litellm.exceptions.MidStreamFallbackError as error:
        if not _is_stream_end_without_finish_reason(error):
            raise


@asynccontextmanager
async def own_stream(stream: object) -> AsyncIterator[None]:
    try:
        yield
    finally:
        # Responses iterators and wrapped Anthropic iterators expose different
        # holders. One owner closes every distinct holder, even on cancellation.
        holders = (
            getattr(
                getattr(stream, "completion_stream", None), "streaming_response", None
            ),
            getattr(stream, "response", None),
            stream,
        )
        closed: set[int] = set()
        for holder in holders:
            if holder is None or id(holder) in closed:
                continue
            closed.add(id(holder))
            close = getattr(holder, "aclose", None)
            if callable(close):
                with anyio.move_on_after(1.0, shield=True):
                    try:
                        await close()
                    except Exception:
                        logger.warning("[LLM] upstream stream cleanup failed")
