"""Opaque browser fills mask the exact values used at the Playwright sink."""

import asyncio
import traceback
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    bound_secret_arguments,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.browser.driver import BrowserDriver, BrowserResource
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS


class _Page:
    def __init__(self, success=False):
        self.fills = []
        self.success = success

    async def fill(self, **arguments):
        self.fills.append(arguments["value"])
        if self.success:
            return None
        raise ValueError(f"Playwright rejected value {arguments['value']}")

    def on(self, *_args):
        pass

    def remove_listener(self, *_args):
        pass


class _Resource:
    def check(self, _page):
        pass

    def serving(self, _page):
        return nullcontext()

    @property
    def navigation_policy(self):
        return self

    @asynccontextmanager
    async def page_lock(self, _identity):
        yield

    def take_plugin_ui_refusal(self):
        return None

    def take_network_denial(self):
        return None


async def _echo(monkeypatch, *, plain=False, success=False, collision=False):
    """Fill a value the boundary filled, with its credentials bound to the call."""
    value = "value" if collision else "fillkey"

    async def configuration(_plugin):
        raise AssertionError("A fill resolves no secret itself")

    driver = BrowserDriver(
        implementations=builtin_implementations("tool-browser"),
    )
    page = _Page(success=success)

    page.url = f"https://example.test/{value}"
    page.viewport_size = {"width": 800}
    page.is_closed = lambda: False
    native_context = MagicMock()
    native_context.pages = [page]
    native_context.new_page = AsyncMock(return_value=page)
    proxy = MagicMock()
    proxy.take_denial.return_value = None
    resource = BrowserResource(
        MagicMock(),
        MagicMock(),
        native_context,
        proxy,
        MagicMock(),
        "browser",
        "browser-context",
        "browser-run",
    )
    monkeypatch.setattr(driver, "open", AsyncMock(return_value=resource))
    context = SimpleNamespace(
        context_id="browser-context",
        run_id="browser-run",
        deadline=actor_test_deadline(),
        network_egress=host_configured_egress,
        resolve_runtime_config=configuration,
    )
    with patch(
        "perdura.plugins.builtin.browser.driver.uuid.uuid4",
        return_value=SimpleNamespace(hex=value),
    ):
        created = await driver.browser_new_page({"browser_id": "browser"}, context)
    member = next(item for item in LOCATOR_MEMBERS if item.name == "fill")
    operation = next(item for item in driver.ops() if item.name == member.operation)

    call = {
        "browser_id": "browser",
        "page_id": created["value"],
        "arguments": {"value": value},
    }

    async def invoke():
        credentials = () if plain else (value,)
        filled = ResolvedSecretArguments(
            arguments=call, credentials=credentials, mask=secret_mask(credentials)
        )
        with bound_secret_arguments(None if plain else filled):
            return await operation.provider(call, context)

    if success:
        answer = await invoke()
        assert page.fills == [value]
        assert set(answer) == {"value", "page", "pages"}
        assert value not in answer["page"]["url"]
        assert answer["pages"] == [value]
        assert answer["page"]["viewport_size"] == {"width": 800}
        assert answer["page"]["is_closed"] is False
        return
    with pytest.raises(Exception) as failure:
        await invoke()
    assert page.fills == [value], repr(failure.value)
    if plain:
        assert isinstance(failure.value, ValueError)
        return
    assert isinstance(failure.value, SecretMaskedError)
    assert isinstance(failure.value.error, ValueError)
    assert value not in str(failure.value)
    assert value not in repr(failure.value)
    assert value not in "".join(traceback.format_exception(failure.value))


@pytest.mark.asyncio
async def test_opaque_fill_masks_playwright_echo(monkeypatch):
    await _echo(monkeypatch)


@pytest.mark.asyncio
async def test_plain_fill_masks_nothing(monkeypatch):
    await _echo(monkeypatch, plain=True)


@pytest.mark.asyncio
async def test_opaque_fill_masks_returned_page_attributes(monkeypatch):
    await _echo(monkeypatch, success=True)


@pytest.mark.asyncio
async def test_fill_mask_preserves_protocol_keys_and_page_ids(monkeypatch):
    await _echo(monkeypatch, success=True, collision=True)


async def _diagnostic():
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _echo(monkeypatch)
        await _echo(monkeypatch, plain=True)
        await _echo(monkeypatch, success=True)
        await _echo(monkeypatch, success=True, collision=True)


if __name__ == "__main__":
    asyncio.run(_diagnostic())
