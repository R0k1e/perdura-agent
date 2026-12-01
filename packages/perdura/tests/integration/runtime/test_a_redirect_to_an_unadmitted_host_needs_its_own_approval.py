"""A web transfer follows a redirect only to a destination something admitted.

A real Host runs with network off and approval on request. The Agent starts a
request or a download against one local origin that redirects to another. The
first destination asks and is approved; the redirect target is a different
endpoint, so it asks again and a denial refuses it before it is reached.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.redirecting_origin import RedirectingOrigin
from helpers.tool_sandbox_lane_support import create_agent_context
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import NetworkEndpointPermissionObject
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.web")


def _pending(state: ContextState):
    return tuple(
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )


async def _answer(host, context_id, state, *, decision, origin) -> None:
    (card,) = _pending(state)
    objects = tuple(
        requirement.object
        for group in card.content.request.permissions
        for requirement in group.requirements
    )
    assert len(objects) == 1
    assert isinstance(objects[0], NetworkEndpointPermissionObject)
    assert (objects[0].host, objects[0].port) == (origin.host, origin.port)
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed provider programs that start one web transfer against local fixture origins; no dependency or launch environment is changed.",
)
def _start_transfer(kind: str, url: str):
    call = (
        f"transfer = await web.request('GET', {url!r})"
        if kind == "request"
        else f"transfer = await web.download({url!r}, filename='landed.json')"
    )
    return execute_python_turn(
        "Start the transfer.",
        f"{call}\nawait scenario_work.wait(transfer)\nawait suspend()",
    )


_COLLECT = execute_python_turn(
    "Collect the transfer's outcome.",
    """try:
    await transfer.get()
    outcome = "reached"
except BaseException as error:
    outcome = type(error).__name__
await scenario_work.complete()
return outcome""",
)


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["request", "download"])
async def test_a_redirect_to_an_unadmitted_host_is_refused_before_it_is_reached(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with RedirectingOrigin() as landing:
        with RedirectingOrigin(redirect_to=landing.url("/landed")) as first:
            turns = grounded_programs(
                _start_transfer(kind, first.url("/start")), _COLLECT
            )
            async with scripted_inference(root, monkeypatch, turns):
                async with open_lane_host(root) as host:
                    configured = await host.http.patch(
                        "/ui-api/v1/settings/instance",
                        json={
                            "execution": {"network": False, "approval": "on-request"}
                        },
                        headers=headers("redirect-network-off", "redirect-network-off"),
                    )
                    assert configured.status_code == 200, configured.text
                    created = await create_agent_context(
                        host.sdk, "Follow the redirect"
                    )
                    state = host_server_state(host.app)

                    asked_first = await wait_for_context_state(
                        state,
                        context_id=created.context_id,
                        predicate=lambda current: bool(_pending(current)),
                        what="the first destination to ask before it is reached",
                    )
                    assert first.hits("/start") == 0
                    await _answer(
                        host,
                        created.context_id,
                        asked_first,
                        decision="approve",
                        origin=first,
                    )

                    # A hop of a transfer already running never asks: it is
                    # refused unless the current permission admits it.
                    ended = await wait_for_context_state(
                        state,
                        context_id=created.context_id,
                        predicate=lambda current: current.record.goal_outcome
                        is not None,
                        what="the goal to report the refused redirect",
                    )
                    assert _pending(ended) == ()
                    assert first.hits("/start") == 1
                    assert landing.hits("/landed") == 0
                    completion = await host.http.get(
                        f"/api/v1/contexts/{created.context_id}/completion",
                        params={"wait_for_result": True},
                    )
                    assert completion.status_code == 200, completion.text
                    assert completion.json()["output"] != "reached"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["request", "download"])
async def test_a_denied_first_destination_is_never_reached(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with RedirectingOrigin() as origin:
        turns = grounded_programs(_start_transfer(kind, origin.url("/start")), _COLLECT)
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                configured = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False, "approval": "on-request"}},
                    headers=headers("denied-network-off", "denied-network-off"),
                )
                assert configured.status_code == 200, configured.text
                created = await create_agent_context(host.sdk, "Reach the origin")
                state = host_server_state(host.app)
                asked = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: bool(_pending(current)),
                    what="the destination to ask before it is reached",
                )
                assert origin.hits("/start") == 0
                await _answer(
                    host, created.context_id, asked, decision="deny", origin=origin
                )
                await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: current.record.goal_outcome is not None,
                    what="the goal to report the refusal",
                )
                assert origin.hits("/start") == 0
