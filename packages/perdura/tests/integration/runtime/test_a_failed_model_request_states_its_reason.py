"""A Step whose model request is refused tells the Dashboard why.

A real Run on the Claude Code route against an endpoint that refuses every
Step request fails. The Dashboard's Run and Step views carry the provider's
typed code and the upstream's own words, masked, so a person can be told the
reason in their language with the provider's text beside it.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.anthropic_messages_endpoint import (
    AnthropicModel,
    messages_refusal,
    route_messages_to,
)
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import write_scripted_models
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program

pytestmark = pytest.mark.contract_family("runtime.provider")

_CLAUDE_CODE_TOKEN = "failed-request-token"  # pragma: allowlist secret
_REFUSAL = f"model is not available to this account; token {_CLAUDE_CODE_TOKEN}"


@pytest.mark.anyio
async def test_a_refused_step_carries_its_code_and_the_upstream_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    await write_scripted_models(
        store_root,
        0,
        (AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),),
    )

    def refuse(request: httpx.Request) -> httpx.Response:
        return messages_refusal(request, _REFUSAL)

    route_messages_to(refuse, monkeypatch)
    async with open_lane_host(store_root) as host:
        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(AssertionError, match="work failed") as failed,
        ):
            await execute_agent_program(host.sdk, "print the marker")
        context_id = str(failed.value).split("context_id=")[1].split()[0]
        dashboard = headers("failed-model-request")
        runs = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/runs", headers=dashboard
        )
        assert runs.status_code == 200, runs.text
        (run,) = [item for item in runs.json()["items"] if item["phase"] == "failed"]
        steps = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/runs/{run['run_id']}/steps",
            headers=dashboard,
        )
        assert steps.status_code == 200, steps.text
        failed_step = steps.json()["items"][-1]
        detail = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/runs/{run['run_id']}/steps/"
            f"{failed_step['step_id']}/detail",
            headers=dashboard,
        )
        assert detail.status_code == 200, detail.text

    expected_words = "model is not available to this account; token ***"
    run_failure = run["model_failure"]
    step_failure = detail.json()["terminal_error"]["model_failure"]
    for stated in (run_failure, step_failure):
        assert stated["code"] == "invalid_configuration", stated
        assert expected_words in stated["upstream"]
        assert "HTTP 400" in stated["upstream"]
        assert _CLAUDE_CODE_TOKEN not in stated["upstream"]


@pytest.mark.anyio
async def test_an_unreadable_reply_states_its_cause_elapsed_and_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    await write_scripted_models(
        store_root,
        0,
        (AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),),
    )

    def unreadable(request: httpx.Request) -> httpx.Response:
        del request
        raise ValueError(f"reply could not be decoded near {_CLAUDE_CODE_TOKEN}")

    route_messages_to(unreadable, monkeypatch)
    async with open_lane_host(store_root) as host:
        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(AssertionError, match="work failed") as failed,
        ):
            await execute_agent_program(host.sdk, "print the marker")
        context_id = str(failed.value).split("context_id=")[1].split()[0]
        runs = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/runs",
            headers=headers("unreadable-model-reply"),
        )
        assert runs.status_code == 200, runs.text
        (run,) = [item for item in runs.json()["items"] if item["phase"] == "failed"]

    stated = run["model_failure"]
    assert stated["code"] == "invalid_response", stated
    assert stated["category"] == "response"
    assert stated["cause_type"] == "builtins.ValueError"
    assert stated["cause"] is not None
    assert "reply could not be decoded" in stated["cause"]
    assert _CLAUDE_CODE_TOKEN not in stated["cause"]
    assert stated["calls"] == 1
    assert stated["elapsed_ms"] is not None and stated["elapsed_ms"] >= 0
