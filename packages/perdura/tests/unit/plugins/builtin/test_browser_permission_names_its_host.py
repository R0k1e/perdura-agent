"""Browser observations retain every Host-held frame destination."""

from unittest.mock import MagicMock

import pytest
from helpers.browser_execution import (
    browser_fixture,
    endpoint,
    invoke,
    prepare,
)
from perdura.abi.plugin.permission import PermissionLevel


@pytest.mark.anyio
async def test_iframe_observation_names_the_frame_and_runs():
    authority, context, driver, page, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ)
    frame = MagicMock()
    frame.url = "https://frame.test/content"
    page.frames = [frame]
    effect = await prepare(driver, context, "browser.page.title")
    assert endpoint("frame.test") in tuple(item.object for item in effect.requirements)
    assert await invoke(effect, context) == {"value": "observed"}
    assert calls.await_count == 1


@pytest.mark.anyio
async def test_call_inputs_are_frozen_before_permission_wait():
    authority, context, driver, _, calls = browser_fixture()
    authority.grant(endpoint(), PermissionLevel.READ_WRITE)
    arguments = {"expression": "1"}

    async def evaluate(member, request, current, **options):
        return {"value": request["arguments"]["expression"]}

    calls.side_effect = evaluate
    effect = await prepare(driver, context, "browser.page.evaluate", arguments)
    arguments["expression"] = "2"
    assert await invoke(effect, context) == {"value": "1"}
