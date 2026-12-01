"""The authority and complete membership of the pinned Playwright input devices."""

from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.browser.locator_classification import (
    ClassificationRow,
    excluded_row,
)
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMemberKind,
    PermissionClass,
)


def _input(name: str) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        info_entry=True,
    )


_EVENT_MEMBERS = tuple(
    excluded_row(name, "accepts a callback")
    for name in ("on", "once", "remove_listener")
)

KEYBOARD_CLASSIFICATION = _EVENT_MEMBERS + tuple(
    _input(name) for name in ("down", "up", "insert_text", "press", "type")
)
MOUSE_CLASSIFICATION = _EVENT_MEMBERS + tuple(
    _input(name) for name in ("move", "down", "up", "click", "dblclick", "wheel")
)
TOUCHSCREEN_CLASSIFICATION = (*_EVENT_MEMBERS, _input("tap"))
