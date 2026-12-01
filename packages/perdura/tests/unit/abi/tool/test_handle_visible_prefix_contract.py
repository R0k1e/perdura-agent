"""A handle names its methods under one path, and nothing can override it.

The prefix is the path a handle occupies in the agent-visible module tree. It
reaches persisted ``ToolCallRecord.tool_name``, so a second way to spell it is
a second name for one call.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle import (
    BaseHandle,
    handle_tool_result_name,
    handle_tool_result_name_for_spec,
)
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from pydantic import Field, ValidationError


def _method(name: str) -> object:
    return handle_method_contract(
        name,
        description=f"Do {name}.",
        signature=f"async def {name}() -> None",
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.NONE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )


class _PrefixedHandle(BaseHandle):
    identity: str = Field(default="one", frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="_PrefixedHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="A handle that states where it lives.",
        visible_prefix="shell.session",
        resource_type="shell",
        identity_fields=("identity",),
        custom_methods=(_method("close"),),
    )


def test_a_handle_method_is_named_by_its_prefix_and_its_method() -> None:
    handle = _PrefixedHandle()

    assert handle_tool_result_name(handle, "close") == "shell.session.close"


def test_the_spec_answers_the_same_name_as_the_instance() -> None:
    handle = _PrefixedHandle()

    assert handle_tool_result_name_for_spec(
        _PrefixedHandle.contract, "close"
    ) == handle_tool_result_name(handle, "close")


def test_an_undeclared_method_has_no_name() -> None:
    with pytest.raises(KeyError):
        handle_tool_result_name_for_spec(_PrefixedHandle.contract, "open")


def test_a_handle_without_a_prefix_is_refused() -> None:
    """Validated as data, because omitting the field is not a callable form."""

    with pytest.raises(ValidationError):
        HandleSpec.model_validate(
            {
                "handle_type": "_NoPrefixHandle",
                "description": "A handle that does not say where it lives.",
                "resource_type": "shell",
                "identity_fields": ("identity",),
                "custom_methods": (_method("close"),),
            }
        )


def test_a_blank_prefix_is_refused() -> None:
    with pytest.raises(ValidationError):
        HandleSpec(
            handle_type="_BlankPrefixHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="A handle whose path is whitespace.",
            visible_prefix="   ",
            resource_type="shell",
            identity_fields=("identity",),
            custom_methods=(_method("close"),),
        )


@pytest.mark.parametrize(
    "prefix",
    ["shell.", ".shell", "shell..session", "Shell.Session", "shell session"],
)
def test_a_prefix_that_is_not_a_dotted_path_is_refused(prefix: str) -> None:
    with pytest.raises(ValidationError):
        HandleSpec(
            handle_type="_BadPathHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="A handle whose path is not a path.",
            visible_prefix=prefix,
            resource_type="shell",
            identity_fields=("identity",),
            custom_methods=(_method("close"),),
        )
