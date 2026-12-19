"""A successful Agent Step without return continues to the next LLM Step.

Owner retracted implicit park: CONTINUE stays CONTINUE. Verify-then-send
remains Agent-correct. These tests pin that a completed block still
starts the next scripted turn without a second Requester message.

One Run carries both: a search Step without suspend continues to a Step that
parks, an operator Message wakes a reply Step without return, and that Step
continues to the returning one.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-step-without-return-continues"),
]

_OBSERVATION_KEY = "a-step-without-return-continues"
_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_REPLY_WITHOUT_RETURN = execute_python_turn(
    "Replying and ending Python without return.",
    """source = me.mailbox[me.step][0]
await source.reply("parked after reply")""",
)

_SEARCH_WITHOUT_SUSPEND = execute_python_turn(
    "Searching and ending Python without suspend.",
    """history = await me.context.search("anything")""",
)

# KEEP: unique contract is that a Step without return continues to this next turn.
_RETURN_AFTER_WAKE = execute_python_turn(
    "Returning after a directed Requester message.",
    """return {"resumed": True}""",
)

# KEEP: await suspend(); the operator Message wakes the reply Step.
_WAIT_FOR_OPERATOR = execute_python_turn(
    "Waiting for one operator Message.",
    """await suspend()""",
)


async def _search_park_reply_return(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _SEARCH_WITHOUT_SUSPEND,
            _WAIT_FOR_OPERATOR,
            _REPLY_WITHOUT_RETURN,
            _RETURN_AFTER_WAKE,
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="search, park, reply, then continue to the return",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=[],
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:step-end-continues"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                execution_state = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and (
                        snapshot.runs[-1].phase is RunPhase.WAITING
                        or snapshot.runs[-1].phase
                        in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
                        or run_outcome(snapshot).status is not RunOutcomeStatus.PENDING
                    ),
                    what="Context execution to reach WAITING",
                )
                assert execution_state.runs[-1].phase is RunPhase.WAITING, (
                    execution_state.runs[-1]
                )
                requests_at_park = inference.request_count
                first_sent = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message="please reply"),
                    idempotency_key=IdempotencyKey("step-end-continues-inbound-1"),
                )
                assert isinstance(first_sent, Success), first_sent
                execution_state = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and (
                        snapshot.runs[-1].phase is RunPhase.SUCCEEDED
                        or snapshot.runs[-1].phase
                        in {RunPhase.FAILED, RunPhase.CANCELLED}
                        or run_outcome(snapshot).status is not RunOutcomeStatus.PENDING
                    ),
                    what="Context execution to reach SUCCEEDED",
                )
                assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, (
                    execution_state.runs[-1]
                )
                return {
                    "requests_at_park": requests_at_park,
                    "requests_after_the_message": inference.request_count
                    - requests_at_park,
                }


async def _requests(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _search_park_reply_return(attempt_root, monkeypatch),
    )


@pytest.mark.anyio
async def test_a_reply_without_return_continues_to_the_next_scripted_turn(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = await _requests(module_temp_root, monkeypatch)

    # The one operator Message drove the reply turn and, with no second
    # Message, the returning turn after it; the Run succeeded.
    assert requests["requests_after_the_message"] == 2


@pytest.mark.anyio
async def test_a_tools_only_step_without_suspend_continues_to_return(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = await _requests(module_temp_root, monkeypatch)

    # The search Step ended its block and the Run took the next turn, the one
    # that parks, before any Message reached it.
    assert requests["requests_at_park"] == 2
