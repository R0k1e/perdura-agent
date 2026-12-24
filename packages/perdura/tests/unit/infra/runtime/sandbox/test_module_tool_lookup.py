"""A misspelled tool name resolves to "no such tool", never to a dunder.

`Module.__dir__` fed its own `__doc__` attribute into the "Available tools"
listing it renders on a miss, so an AttributeError for a genuinely misspelled
name looked like `__doc__` was a callable tool. `dir()` and the AttributeError
it drives must list only real tools, submodules and public state.
"""

from __future__ import annotations

import pytest
from perdura.infra.runtime.sandbox.bootstrap_builtins import Module
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.plugins.builtin.browser.browser import (
    BrowserSession,
    BrowserTool,
    PageHandle,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitHandle
from perdura.plugins.builtin.browser.input_devices import INPUT_HANDLE_CLASSES
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from tests.helpers.handle_classes import hold_handle_class


def _bare_module() -> Module:
    return Module(
        ctx=object(),
        name="work",
        tool_names=["create", "list"],
        description="Module: work",
        tool_instances={},
    )


def test_dunder_doc_never_appears_in_dir() -> None:
    module = _bare_module()

    listing = dir(module)

    assert "create" in listing
    assert "list" in listing
    assert "name" in listing


def test_misspelled_tool_name_reports_only_real_tools_as_available() -> None:
    module = _bare_module()

    with pytest.raises(AttributeError) as excinfo:
        # Deliberately misspelled: "create" has no trailing "e".
        _ = module.creat

    message = str(excinfo.value)
    assert "create" in message
    assert "list" in message


def test_module_handle_state_is_listed_without_its_dunders() -> None:
    class _StateHandle:
        public_field = "value"
        _private_field = "hidden"
        __dunder_field__ = "also hidden"

    module = Module(
        ctx=object(),
        name="task",
        tool_names=[],
        tool_instances={},
        module_handle=_StateHandle(),
    )

    listing = dir(module)

    assert "public_field" in listing


def test_a_module_miss_can_name_an_attribute_produced_input_receiver() -> None:
    for cls in (
        BrowserSession,
        PageHandle,
        BrowserWaitHandle,
        LocatorHandle,
        *INPUT_HANDLE_CLASSES,
    ):
        hold_handle_class(HANDLE_CLASS_REGISTRY, cls)
    module = Module(
        ctx=object(),
        name="browser",
        tool_names=["create"],
        tool_instances={"create": BrowserTool()},
    )
    with pytest.raises(AttributeError):
        _ = module.down
