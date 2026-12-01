"""Typed live-browser capabilities from the admitted Builtin source package."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonValue
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.resource_driver import FDResource
from perdura.abi.plugin.ui import PluginUiResolver
from perdura.primitive.identities import ContextId
from playwright.async_api import Page

from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module


@runtime_checkable
class BrowserRuntime(PluginKernelOpRegistrar, Protocol):
    async def browser_create(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]: ...

    async def browser_new_page(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]: ...

    async def browser_close(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> object: ...

    async def open(self, args: dict[str, object], ctx: StepKernelCtx) -> FDResource: ...

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool: ...

    def bind_plugin_ui(self, resolver: PluginUiResolver) -> None: ...


@runtime_checkable
class BrowserPageResource(FDResource, Protocol):
    def page(self, page_id: str) -> Page: ...


@runtime_checkable
class _BrowserDriverModule(Protocol):
    def BrowserDriver(
        self, *, implementations: PluginImplementationResolver
    ) -> BrowserRuntime: ...


def create_browser_driver() -> BrowserRuntime:
    module = builtin_plugin_module("tool-browser", "driver")
    assert isinstance(module, _BrowserDriverModule)
    driver = module.BrowserDriver(
        implementations=builtin_implementations("tool-browser")
    )
    assert isinstance(driver, BrowserRuntime)
    return driver


def browser_call_not_finished_type() -> type[Exception]:
    value: object = builtin_plugin_module(
        "tool-browser", "operation_budget"
    ).BrowserCallNotFinished
    assert isinstance(value, type) and issubclass(value, Exception)
    return value
