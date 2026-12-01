"""A navigation (`page.goto`) absorbs one transient proxy-side connection reset.

Scenario: BROWSER-PROXY-NOISE-001-NAVIGATE-ABSORBS-ONE-TRANSIENT-RESET.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.browser_runtime import create_browser_driver
from helpers.reset_origin import ResetThenServeOrigin, authority_for
from helpers.tool_permission_enforcement import registration_of
from loguru import logger
from perdura.abi.execution.context import StepKernelCtx


@pytest.mark.asyncio
async def test_goto_absorbs_one_transient_reset_and_still_completes() -> None:
    with ResetThenServeOrigin(resets_before_success=1) as origin:
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = "context-browser-navigate-reset"
        context.run_id = "run-browser-navigate-reset"
        context.deadline = actor_test_deadline()
        context.network_egress = authority_for(origin)
        driver = create_browser_driver()

        records: list[object] = []
        sink_id = logger.add(records.append, level=0)
        try:
            created = await driver.browser_create({}, context)
            browser_id = str(created["browser_id"])
            opened = await driver.browser_new_page({"browser_id": browser_id}, context)
            page = {"browser_id": browser_id, "page_id": str(opened["value"])}
            navigated = await registration_of(
                driver.ops(), "browser.page.goto"
            ).provider({**page, "arguments": {"url": origin.url}}, context)
            assert isinstance(navigated, dict)
            answered = navigated["value"]
            assert isinstance(answered, dict)
            assert answered["ok"] is True
            text = await registration_of(
                driver.ops(), "browser.locator.text_content"
            ).provider(
                {
                    **page,
                    "chain": {
                        "steps": [
                            {"method": "locator", "kwargs": {"selector": "#result"}}
                        ]
                    },
                    "arguments": {},
                },
                context,
            )
            assert isinstance(text, dict)
            await driver.browser_close({"browser_id": browser_id}, context)
        finally:
            logger.remove(sink_id)

        assert text["value"] == "served after retry"
        assert origin.connection_count >= 2
        assert any(
            "Browser navigate retrying once after a transient proxy disconnect"
            in message.record["message"]
            for message in records
        )


@pytest.mark.asyncio
async def test_goto_reports_a_reset_that_persists_past_the_one_retry() -> None:
    with ResetThenServeOrigin(resets_before_success=99) as origin:
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = "context-browser-navigate-reset-persistent"
        context.run_id = "run-browser-navigate-reset-persistent"
        context.deadline = actor_test_deadline()
        context.network_egress = authority_for(origin)
        driver = create_browser_driver()

        created = await driver.browser_create({}, context)
        browser_id = str(created["browser_id"])
        opened = await driver.browser_new_page({"browser_id": browser_id}, context)
        page = {"browser_id": browser_id, "page_id": str(opened["value"])}
        with pytest.raises(Exception) as excinfo:
            await registration_of(driver.ops(), "browser.page.goto").provider(
                {**page, "arguments": {"url": origin.url}}, context
            )
        await driver.browser_close({"browser_id": browser_id}, context)

        assert "net::ERR_" in str(excinfo.value)
        # Exactly the one retry from navigate_once_more_on_reset, not an unbounded loop.
        assert origin.connection_count == 2


pytestmark = [pytest.mark.contract_family("runtime.browser")]
