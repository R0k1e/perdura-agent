"""A call already running meets a refusal of the network as a permission denial.

A real Host runs with the network off and asks nothing. One origin is allowed
for good and redirects to one that is not, so the refusal comes in the middle
of the call: the code reads that the permission was refused, and the person
reads what would allow it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.redirecting_origin import RedirectingOrigin
from helpers.tool_sandbox_lane_support import create_agent_context
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    FINAL_REFUSAL_STATEMENT,
    NetworkEndpointPermissionObject,
)
from perdura.kernel.communication.models import InteractionRequestContent

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.browser")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="One fixed provider program opens one page of local fixture origins; no dependency or launch environment is changed.",
)
@pytest.mark.anyio
async def test_code_reads_a_refusal_in_the_middle_of_its_call_as_a_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with (
        RedirectingOrigin() as landing,
        RedirectingOrigin(redirect_to=landing.url("/landed")) as first,
    ):
        turn = execute_python_turn(
            "Open the page and keep what it says.",
            f"""outcome = "reached"
try:
    session = await browser.create()
    page = await session.new_page()
    await page.goto({first.url("/start")!r})
except Exception as error:
    outcome = f"{{type(error).__name__}}: {{error}}"
{return_expression("outcome")}""",
        )
        async with (
            scripted_inference(root, monkeypatch, (turn,)),
            open_lane_host(root) as host,
        ):
            allowed = {"kind": "network", "target": f"{first.host}:{first.port}"}
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "execution": {
                        "network": False,
                        "approval": "never",
                        "always_allow": [allowed],
                    }
                },
                headers=headers("network-off", "network-off"),
            )
            assert changed.status_code == 200, changed.text
            created = await create_agent_context(host.sdk, "Follow the redirect")
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=created.context_id,
                predicate=lambda current: run_outcome(current).status
                is not RunOutcomeStatus.PENDING,
                what="the code to report the refused hop",
            )
            assert landing.hits("/landed") == 0
            outcome = run_outcome(ended)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
            assert FINAL_REFUSAL_STATEMENT in str(outcome.output)
            [explained] = [
                message.content.request
                for message in ended.communication.all_messages()
                if isinstance(message.content, InteractionRequestContent)
                and isinstance(message.content.request, ApprovalRequest)
            ]
            assert not explained.waits_for_decision
            [permission] = explained.permissions
            [requirement] = permission.requirements
            assert isinstance(requirement.object, NetworkEndpointPermissionObject)
            assert requirement.object.port == landing.port
