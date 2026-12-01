"""The one bound on a Mailbox item's gist.

Every row is bounded the
same way, whatever message it carries. A gist longer than
``MAILBOX_ITEM_TEXT_CHAR_LIMIT`` characters is shown as its first and last half
of that many characters around the one omission line, by ``fold_text``. The
line names the row's own gist coordinate. A gist within the bound is shown
whole and carries no mark. A string gist is measured and folded as the string
it is; any other gist as the Python literal the row would render. A long-text
marker's stored display is shown as ``gist_excerpt`` without a second fold;
its omission line names this row's gist.

Nothing here reads the message's name, its tool, its authority or its
admission tier, and nothing recorded changes: the whole gist stays at
``me.mailbox[s][i].gist``. That is the gist, which for a tool result is what
its tool authored and not necessarily the value the call returned.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.long_text import (
    LongTextMarker,
    LongTextMarkerBody,
    parse_long_text_marker,
)
from perdura.abi.json import JsonValue, project_boundary_model
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.long_text import (
    expand_long_text_for_measure,
    project_long_text_displays,
)
from perdura.primitive import text as primitive_text
from perdura.primitive.text import (
    Keep,
    RecoveryKind,
    fold_text,
    omission_comment,
    omission_line,
    read_omission,
    whole_at,
)

# The projection fields an empty list is a real, meaningful value for rather
# than an absence: a tool result's own gist value (MAILBOX-ITEM-002,
# `a-mailbox-item-is-written-for-its-reader`'s "an empty list renders as a
# list" scenario -- `task.list()` finding nothing must
# render `gist: []`, not look absent). Named here, once, rather than
# threaded as a parameter through every call site: the set of field names
# that mean "this projection's own value" across every registered
# presentation is small and closed, and every one of them is checked only at
# the top level of one message's own data (see `_rendered_data`'s
# `is_top_level` guard) -- a nested field of the same name keeps the
# ordinary drop-when-empty behavior.
_OWN_VALUE_FIELD_NAMES = frozenset({"gist"})


@dataclass(frozen=True)
class GistRendering:
    """One row's gist line and the omission comment it owes, if any.

    ``guide`` holds omission metadata outside the Python literal in ``line``.
    Both a partial excerpt and an empty excerpt name the original gist.
    """

    line: str
    guide: tuple[str, ...] = ()


def rendered_gist(payload: JsonValue) -> str:
    """The Python literal a row shows for a gist it shows whole."""

    return python_literal(_payload_for_render(project_long_text_displays(payload)))


def mailbox_gist_characters(payload: JsonValue) -> int:
    """How many characters the bound counts for one gist.

    A producer that authors its own item measures it with this function, so
    its budget and the Mailbox's bound are one measure. A spilled long string
    counts as its total length, matching the value before it was stored once.
    """

    marker = parse_long_text_marker(payload)
    if marker is not None:
        return marker.long_text.total_characters
    return len(_gist_text(expand_long_text_for_measure(payload)))


def _excerpt_rendering(display: str) -> GistRendering:
    """Omission metadata is a comment beside the excerpt, outside its literal."""

    body: list[str] = []
    comments: list[str] = []
    for line in display.split("\n"):
        omission = read_omission(line)
        if omission is None:
            body.append(line)
        else:
            comments.append(f"# {line}")
    return GistRendering(
        line=f"gist_excerpt = {python_literal(chr(10).join(body))}",
        guide=tuple(comments),
    )


def render_gist(
    payload: JsonValue, *, coordinate: str, compact: bool = False
) -> GistRendering:
    """One row's gist under the one bound.

    ``compact`` is the form a row takes when the section has no room for its
    body: it shows none of the gist and still says where the whole gist is.
    A marker's stored display is the fold of that gist. It is shown as
    ``gist_excerpt`` without folding again, and its omission line names this
    row's gist.
    """

    marker = parse_long_text_marker(payload)
    place = whole_at(f"{coordinate}.gist")
    if marker is not None:
        if compact:
            return GistRendering(
                line=f"gist_excerpt = {python_literal('')}",
                guide=(
                    omission_comment(
                        marker.long_text.total_characters, "characters", place
                    ),
                ),
            )
        shown = _aimed_display(
            marker.long_text.display,
            omitted=marker.long_text.total_characters
            - primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT,
            place=place,
        )
        return _excerpt_rendering(shown)
    aimed = _aimed_payload(payload, place=place)
    text = _gist_text(project_long_text_displays(aimed))
    if compact:
        if not text:
            return GistRendering(line=f"gist_excerpt = {python_literal('')}")
        return GistRendering(
            line=f"gist_excerpt = {python_literal('')}",
            guide=(omission_comment(len(text), "characters", place),),
        )
    display = fold_text(
        text,
        limit=primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=place,
    )
    if display.omitted_characters == 0:
        return GistRendering(line=f"gist = {rendered_gist(aimed)}")
    return _excerpt_rendering(display.text)


def _gist_text(payload: JsonValue) -> str:
    return payload if isinstance(payload, str) else rendered_gist(payload)


def _aimed_payload(payload: JsonValue, *, place: str) -> JsonValue:
    """Point a nested long-text fold at this row's gist before it is inlined."""

    marker = parse_long_text_marker(payload)
    if marker is not None:
        shown = _aimed_display(
            marker.long_text.display,
            omitted=marker.long_text.total_characters
            - primitive_text.MAILBOX_ITEM_TEXT_CHAR_LIMIT,
            place=place,
        )
        if shown == marker.long_text.display:
            return payload
        return project_boundary_model(
            LongTextMarker(
                long_text=LongTextMarkerBody(
                    ref=marker.long_text.ref,
                    total_characters=marker.long_text.total_characters,
                    display=shown,
                )
            )
        )
    if isinstance(payload, dict):
        return {key: _aimed_payload(item, place=place) for key, item in payload.items()}
    if isinstance(payload, list):
        return [_aimed_payload(item, place=place) for item in payload]
    return payload


def _aimed_display(display: str, *, omitted: int, place: str) -> str:
    return "\n".join(
        _aimed_line(line, omitted=omitted, place=place) for line in display.split("\n")
    )


def _aimed_line(line: str, *, omitted: int, place: str) -> str:
    parsed = read_omission(line)
    if parsed is None or parsed.where == place:
        return line
    retarget = parsed.recovery is RecoveryKind.NONE or (
        parsed.things == "characters" and parsed.count == omitted
    )
    if not retarget:
        return line
    if line.lstrip().startswith("#"):
        return omission_comment(parsed.count, parsed.things, place)
    return omission_line(parsed.count, place)


def _payload_for_render(payload: JsonValue) -> JsonValue:
    if payload == []:
        return payload
    if isinstance(payload, dict | list):
        return _rendered_data(payload, is_top_level=False)
    return payload


def _rendered_data(value: JsonValue, *, is_top_level: bool = True) -> JsonValue:
    """Drop the fields whose value says nothing, for rendering only.

    A null or empty field states that the projection has no value there,
    which the reader already knows from its absence. The structured
    projection keeps every key, so no recorded snapshot and no Dashboard
    reader observes this filter (MAILBOX-ITEM-002).

    One exception: a projection's own value/returned field (named in
    `_OWN_VALUE_FIELD_NAMES`) is never dropped for being an empty list, only
    for being `None` -- a genuinely empty list is a fact ("this call found
    nothing"), not an absent one. This exemption applies only to the
    top-level fields of the one message data dict this function is called
    on; a nested optional field of the same name (were one ever to exist)
    still drops when empty, because `is_top_level` is never propagated past
    the first recursive step.
    """

    if isinstance(value, dict):
        rendered: dict[str, JsonValue] = {}
        for key, item in value.items():
            is_preserved_empty_list = (
                is_top_level and key in _OWN_VALUE_FIELD_NAMES and item == []
            )
            if not is_preserved_empty_list and _is_empty(item):
                continue
            rendered[key] = _rendered_data(item, is_top_level=False)
        return rendered
    if isinstance(value, list):
        return [_rendered_data(item, is_top_level=False) for item in value]
    return value


def _is_empty(value: JsonValue) -> bool:
    return value is None or value == "" or value == [] or value == {}


__all__ = [
    "GistRendering",
    "mailbox_gist_characters",
    "render_gist",
    "rendered_gist",
]
