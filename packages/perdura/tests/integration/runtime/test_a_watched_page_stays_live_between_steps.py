"""A page the browser holds keeps talking to its origin while the Agent is idle.

A real Host runs a scripted Agent that opens a page whose script polls its origin
and then ends its inference. The page is the session's, so it keeps polling at
its own rate between requests under the Context's current network permission,
and what it fetched while the Agent was away is on the page at the next
CodeRun. A permission revoked while the Agent is idle stops the page's traffic.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import answered, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.polling_origin import PollingOrigin
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.browser")

_PARK_SECONDS = 5.0
_CHANGED = "arrived while the Agent was parked"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds one fixed provider program that drives a headless browser against one local fixture origin; no dependency or launch environment is changed.",
)
def _open_and_park(port: int):
    return code_tool_turn(
        "Opening the watched page, then waiting.",
        f"""session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:{port}/")""",
    )


_READ_THE_PAGE = code_tool_turn(
    "Reading what the page shows now.",
    """shown = await page.locator("#message").inner_text()
shown""",
)


async def _park(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Watch the page.",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    idle = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            fact.phase is RunPhase.SUCCEEDED for fact in inference_read_facts(state)
        ),
        what="the first inference to end with its page open",
    )
    (opened,) = idle.code_runs.settled
    assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
    return context_id


async def _completion(host: LaneHost, context_id: str, message_id: str) -> dict:
    ended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: answered(state, message_id)
        and run_outcome(state).status is not RunOutcomeStatus.PENDING,
        what="the Agent's Run to end",
    )
    outcome = run_outcome(ended)
    return {"status": outcome.status.value, "output": outcome.output}


@pytest.mark.anyio
async def test_a_page_keeps_polling_while_the_agent_is_parked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with PollingOrigin() as origin:
        turns = (_open_and_park(origin.port), "Watching.", _READ_THE_PAGE, "Read.")
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                context_id = await _park(host, "watched-page-polls")
                origin.message = _CHANGED
                assert await anyio.to_thread.run_sync(
                    origin.wait_for_rendered, _CHANGED, 60
                )

                message_id = await post_directed_message(
                    host, context_id, "Read the page."
                )
                report = await _completion(host, context_id, message_id)

    assert (report["status"], report["output"]) == ("returned", _CHANGED)


@pytest.mark.anyio
async def test_a_revoked_network_permission_stops_a_parked_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with PollingOrigin() as origin:
        turns = (_open_and_park(origin.port), "Watching.")
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                await _park(host, "watched-page-revoked")
                assert await anyio.to_thread.run_sync(origin.wait_for_hits, 1, 60)
                changed = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False, "approval": "never"}},
                    headers={
                        "X-Request-ID": "watched-page:revoke",
                        "Idempotency-Key": "watched-page:revoke",
                    },
                )
                assert changed.status_code == 200, changed.text
                await anyio.sleep(1.0)
                settled = origin.hits
                await anyio.sleep(_PARK_SECONDS / 2)
                after = origin.hits

    assert after == settled


_FAIL_OWN_WAY = code_tool_turn(
    "Running a page script that fails by itself.",
    """try:
    await page.evaluate("() => { throw new Error('page-script-boom') }")
    failure = "no failure"
except Exception as error:
    failure = str(error)
failure""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs drive a headless browser against one local fixture origin; no dependency or launch environment is changed.",
)
@pytest.mark.anyio
async def test_a_paused_contexts_page_keeps_its_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with PollingOrigin() as origin:
        turns = (_open_and_park(origin.port), "Watching.")
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                context_id = await _park(host, "watched-page-paused")
                owner = RemoteContextId(context_id)
                initial = (await host.sdk.contexts.state(owner)).unwrap()
                paused = (
                    await host.sdk.contexts.pause(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=initial.control_revision
                        ),
                        idempotency_key=IdempotencyKey("watched-page-pause"),
                    )
                ).unwrap()
                assert paused.status.value == "paused"
                before = origin.hits
                assert await anyio.to_thread.run_sync(
                    origin.wait_for_hits, before + 2, 60
                )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs drive a headless browser against one local fixture origin; no dependency or launch environment is changed.",
)
@pytest.mark.anyio
async def test_a_refused_background_request_is_not_the_next_actions_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    # The page asks a host nothing granted, after the call that opened it has
    # returned, so the Agent is away when the request is refused.
    with PollingOrigin(
        polls="http://ungranted.example.test", start_after_ms=1500
    ) as origin:
        turns = (_open_and_park(origin.port), "Watching.", _FAIL_OWN_WAY, "Read.")
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                context_id = await _park(host, "watched-page-own-failure")
                await anyio.sleep(3.5)
                state = host_server_state(host.app).services.runtime.resident_state(
                    context_id
                )
                asked = [
                    message
                    for message in state.communication.all_messages()
                    if isinstance(message.content, InteractionRequestContent)
                    and isinstance(message.content.request, ApprovalRequest)
                ]
                message_id = await post_directed_message(
                    host, context_id, "Run the script."
                )
                report = await _completion(host, context_id, message_id)

    assert asked == []
    assert report["status"] == "returned"
    assert "page-script-boom" in str(report["output"])
