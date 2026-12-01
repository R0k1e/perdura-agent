"""What the tool_result row of each browser read says.

A browser member is generated from Playwright, so its row form is classified
here, once, by member name. Every member that reads the page or runs script
has an entry, and building the contract of one that has none is refused: a
new read cannot reach the catalog without someone deciding what its row says.
A member of any other kind answers with a Handle, a saved path, what a
navigation returned or nothing, and its row is that value.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.gist import (
    cut_strings,
    digest_outcome,
    last_items,
    shape_digest,
    text_digest,
)
from perdura.abi.tool.specification import ToolGist
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMember,
    LocatorMemberKind,
    ResultAdapter,
)

_ENTRY_PREVIEW_ITEMS = 3
_ENTRY_PREVIEW_CHARS = 120


def page_text_digest(value: object) -> object:
    """``{chars, lines, head}`` of the page's or an element's markup."""

    if isinstance(value, str):
        return text_digest(value)
    return shape_digest(value)


def entry_list_digest(value: object) -> object:
    """``{items, last}`` of the page's recorded messages, errors or requests."""

    if not isinstance(value, list):
        return shape_digest(value)
    return {
        "items": len(value),
        "last": [
            cut_strings(entry, _ENTRY_PREVIEW_CHARS)
            for entry in last_items(value, _ENTRY_PREVIEW_ITEMS)
        ],
    }


def script_result_digest(value: object) -> object:
    """``{type, items or keys, chars, head}`` of what a script returned."""

    return shape_digest(value)


_THE_VALUE = None
"""The row is what the read answered: a scalar, or the text the Agent asked to see."""

READ_GISTS: Mapping[str, Callable[[object], object] | None] = {
    "aria_snapshot": _THE_VALUE,
    "content": page_text_digest,
    "inner_html": page_text_digest,
    "inner_text": _THE_VALUE,
    "text_content": _THE_VALUE,
    "all_inner_texts": _THE_VALUE,
    "all_text_contents": _THE_VALUE,
    "console_messages": entry_list_digest,
    "page_errors": entry_list_digest,
    "requests": entry_list_digest,
    "evaluate": script_result_digest,
    "evaluate_all": script_result_digest,
    "bounding_box": _THE_VALUE,
    "count": _THE_VALUE,
    "get_attribute": _THE_VALUE,
    "input_value": _THE_VALUE,
    "is_checked": _THE_VALUE,
    "is_disabled": _THE_VALUE,
    "is_editable": _THE_VALUE,
    "is_enabled": _THE_VALUE,
    "is_hidden": _THE_VALUE,
    "is_visible": _THE_VALUE,
    "title": _THE_VALUE,
}

_READS_THE_PAGE = frozenset({LocatorMemberKind.READ, LocatorMemberKind.SCRIPT})
_ANSWERS_WITH_PAGE_DATA = frozenset({ResultAdapter.NONE, ResultAdapter.SUMMARY})


def _digest(member: LocatorMember) -> Callable[[object], object] | None:
    if (
        member.kind not in _READS_THE_PAGE
        or member.adapter not in _ANSWERS_WITH_PAGE_DATA
    ):
        return None
    if member.name not in READ_GISTS:
        raise ValueError(
            f"browser member {member.name!r} reads the page but has no entry in "
            "READ_GISTS; state the digest its tool_result row carries, or that "
            "its row is its value"
        )
    return READ_GISTS[member.name]


def member_gist(member: LocatorMember) -> ToolGist:
    """The row form one exposed browser member declares."""

    return ToolGist.VALUE if _digest(member) is None else ToolGist.DIGEST


def member_outcome(member: LocatorMember, value: object) -> object:
    """What a member's call hands back: its value, with its digest when it declares one."""

    digest = _digest(member)
    if digest is None:
        return value
    outcome: ToolCallOutcome[object] = digest_outcome(value, digest)
    return outcome


__all__ = [
    "READ_GISTS",
    "entry_list_digest",
    "member_gist",
    "member_outcome",
    "page_text_digest",
    "script_result_digest",
]
