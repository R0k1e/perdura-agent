"""Browser calls follow the sandbox network switch before touching their page."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.browser_execution import (
    INSTANCE,
    OWNER,
    browser_fixture,
    endpoint,
    invoke,
    prepare,
)
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.permission import (
    BrowserWorkspacePermissionObject,
    PermissionDeniedError,
    PermissionLevel,
)


class _AsyncReleaseMock(MagicMock):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stop = AsyncMock()
        self.close = AsyncMock()


def _confine_network(authority, *, allowed_host: str = "example.test") -> None:
    original = authority.lineage

    async def lineage(context_id):
        base = await original(context_id)
        return base.model_copy(
            update={
                "network": False,
                "approval": ApprovalPolicy.NEVER,
                "always_allow": (
                    AlwaysAllowEntry(
                        kind=EscalationKind.NETWORK,
                        target=f"{allowed_host}:443",
                    ),
                ),
            }
        )

    authority.lineage = lineage


@pytest.mark.anyio
async def test_network_on_observes_the_page_and_runs_javascript():
    authority, context, driver, _, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ)
    read = await prepare(driver, context, "browser.page.title")
    assert await invoke(read, context) == {"value": "observed"}
    script = await prepare(
        driver, context, "browser.page.evaluate", {"expression": "1"}
    )
    assert await invoke(script, context) == {"value": "observed"}
    assert calls.await_count == 2


@pytest.mark.anyio
async def test_always_allow_covers_one_host_and_network_off_denies_another():
    authority, context, driver, _, calls = browser_fixture()
    _confine_network(authority)
    authority.grant(endpoint(), PermissionLevel.READ_WRITE)
    script = await prepare(
        driver, context, "browser.page.evaluate", {"expression": "1"}
    )
    assert await invoke(script, context) == {"value": "observed"}
    navigation = await prepare(
        driver, context, "browser.page.goto", {"url": "https://other.test/"}
    )
    with pytest.raises(PermissionDeniedError) as failure:
        await invoke(navigation, context)
    assert tuple(item.object for item in failure.value.requirements) == (
        endpoint("other.test"),
    )
    assert calls.await_count == 1


@pytest.mark.anyio
async def test_stored_none_does_not_block_a_prepared_page_call():
    authority, context, driver, _, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ_WRITE)
    effect = await prepare(
        driver, context, "browser.page.evaluate", {"expression": "1"}
    )
    await context.require_permissions(effect.requirements, ownership=effect.ownership)
    authority.grant(endpoint(), PermissionLevel.NONE)
    assert await effect.invoke(context) == {"value": "observed"}
    assert calls.await_count == 1


@pytest.mark.anyio
async def test_prepared_target_does_not_follow_a_changed_page():
    authority, context, driver, page, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ_WRITE)
    effect = await prepare(
        driver, context, "browser.page.evaluate", {"expression": "1"}
    )
    page.url = "https://other.test/"
    with pytest.raises(ValueError):
        await invoke(effect, context)
    assert calls.await_count == 0


@pytest.mark.anyio
async def test_stored_workspace_none_does_not_block_close(monkeypatch):
    monkeypatch.setattr("helpers.browser_execution.MagicMock", _AsyncReleaseMock)
    authority, context, driver, _, _ = browser_fixture()
    target = BrowserWorkspacePermissionObject(
        instance_id=INSTANCE, context_id=OWNER, profile_identity="playwright_chromium"
    )
    authority.grant(target, PermissionLevel.NONE)
    close = next(item for item in driver.ops() if item.name == "browser.close")
    effect = await close.prepare({"browser_id": "browser"}, context)
    closed = await invoke(effect, context)
    assert closed["closed"] is True
    assert not driver.holds({"browser_id": "browser"}, context_id=OWNER)


@pytest.mark.anyio
async def test_page_membership_is_structural_even_with_endpoint_grant():
    authority, context, driver, _, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ_WRITE)
    context.context_id = "another-context"
    with pytest.raises(ValueError):
        await prepare(driver, context, "browser.page.title")
    assert calls.await_count == 0
