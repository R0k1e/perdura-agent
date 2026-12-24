from __future__ import annotations

from typing import ClassVar

import pytest
from helpers.tool_surfaces import register_tool_classes
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
    handle_method_contract,
)
from perdura.app.plugin_host.registry import PluginRegistry
from pydantic import Field


class _NarrowedPositionalTool(Tool):
    """Declares a positional argument its implementation refuses to accept."""

    contract: ClassVar[ToolSpec] = tool_contract(
        name="narrowed",
        description="Probe tool declaring a call its implementation rejects.",
        signature="await narrowed(target: str) -> None",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.NONE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, *, target: str) -> None:
        del target


class _HonoredCallTool(Tool):
    """Accepts every call its declared signature promises."""

    contract: ClassVar[ToolSpec] = tool_contract(
        name="honored",
        description="Probe tool whose implementation answers its own signature.",
        signature="await honored(target: str) -> None",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.NONE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, target: str) -> None:
        del target


class NarrowedMethodHandle(BaseHandle):
    """Declares a handle method whose implementation refuses the declared call."""

    probe_id: str = Field(default="", frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="NarrowedMethodHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Probe handle declaring a method call its implementation rejects.",
        visible_prefix="probe.narrowed_method",
        resource_type="probe",
        identity_fields=("probe_id",),
        custom_methods=(
            handle_method_contract(
                "open",
                description="Probe method declaring a call its implementation rejects.",
                signature="async def open(target: str) -> None",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.NONE,
                gist=ToolGist.VALUE,
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    class open(HandleTool):
        async def __call__(self, *, target: str) -> None:
            del target


def test_registering_a_tool_that_narrows_its_declared_call_is_refused() -> None:
    registry = PluginRegistry()
    with pytest.raises(ValueError):
        register_tool_classes(registry, "probe", tools=(_NarrowedPositionalTool,))
    assert registry.iter_tool_specs() == ()


def test_registering_a_tool_that_answers_its_declared_call_is_accepted() -> None:
    registry = PluginRegistry()
    register_tool_classes(registry, "probe", tools=(_HonoredCallTool,))
    assert [spec.qualified_name for spec in registry.iter_tool_specs()] == [
        "probe.honored"
    ]


def test_registering_a_handle_method_that_narrows_its_declared_call_is_refused() -> (
    None
):
    registry = PluginRegistry()
    with pytest.raises(ValueError):
        register_tool_classes(registry, "", handles=(NarrowedMethodHandle,))
    assert registry.list_handle_specs() == ()
