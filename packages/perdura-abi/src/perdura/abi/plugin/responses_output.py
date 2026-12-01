"""Which output items one OpenAI Responses completion carries.

A streamed completion surfaces its items twice: each in its own
`response.output_item.done` event, keyed by `output_index`, and again in the
terminal event's `response.output` snapshot, which some backends leave thin.
`assemble_responses_output_items` is the one reading of the two, shared by
every Responses adapter: streamed items come first, an item only the snapshot
holds is appended, and an item is matched by its identity, never by its
position.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

__all__ = ["assemble_responses_output_items", "record_streamed_function_call"]

_FUNCTION_CALL = "function_call"
_OUTPUT_ITEM_ADDED = "response.output_item.added"
_ARGUMENTS_DELTA = "response.function_call_arguments.delta"


def assemble_responses_output_items(
    streamed: Mapping[int, object],
    terminal: Sequence[object],
) -> list[object]:
    """The completion's items: streamed first, then terminal-only identities.

    An item is identified by its `call_id` when it is a function call and by
    its `id` otherwise; an identity seen twice is kept once. A terminal item
    with no identity cannot be matched against the stream, so it is read only
    when the stream surfaced nothing.
    """

    items: list[object] = []
    seen: set[tuple[str, str]] = set()
    for index in sorted(streamed):
        item = streamed[index]
        identity = _identity(item)
        if identity is not None:
            if identity in seen:
                continue
            seen.add(identity)
        items.append(item)
    for item in terminal:
        identity = _identity(item)
        if identity is None:
            if not streamed:
                items.append(item)
            continue
        if identity in seen:
            continue
        seen.add(identity)
        items.append(item)
    return items


def record_streamed_function_call(
    streamed: dict[int, dict[str, object]], event_type: str, event: object
) -> None:
    """Hold a function call the stream opened, with its arguments so far.

    `response.output_item.added` opens the call at its `output_index`, each
    `response.function_call_arguments.delta` extends its arguments, and the
    call's own `response.output_item.done` later replaces it whole. A reply
    cut at the output limit can end before that done event, and the terminal
    snapshot can leave the call out, so the call read so far is what remains.
    """

    index = _field(event, "output_index")
    if not isinstance(index, int) or isinstance(index, bool):
        return
    if event_type == _OUTPUT_ITEM_ADDED:
        item = _field(event, "item")
        if _field(item, "type") != _FUNCTION_CALL or index in streamed:
            return
        arguments = _field(item, "arguments")
        streamed[index] = {
            "type": _FUNCTION_CALL,
            "id": _field(item, "id"),
            "call_id": _field(item, "call_id"),
            "name": _field(item, "name"),
            "arguments": arguments if isinstance(arguments, str) else "",
        }
        return
    if event_type == _ARGUMENTS_DELTA:
        held = streamed.get(index)
        delta = _field(event, "delta")
        if held is None or held.get("type") != _FUNCTION_CALL:
            return
        if isinstance(delta, str):
            held["arguments"] = f"{held.get('arguments') or ''}{delta}"


def _identity(item: object) -> tuple[str, str] | None:
    if _field(item, "type") == _FUNCTION_CALL:
        call_id = _field(item, "call_id")
        if isinstance(call_id, str) and call_id:
            return ("call", call_id)
    item_id = _field(item, "id")
    if isinstance(item_id, str) and item_id:
        return ("item", item_id)
    return None


def _field(item: object, name: str) -> object:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)
