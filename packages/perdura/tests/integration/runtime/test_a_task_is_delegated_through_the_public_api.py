"""The Public API delegates a task to a Context and reads its WorkItem result.

A real Host runs a Workspace on the CodeRun path; the model's turns are
scripted. The operator creates the Workspace, delegates one task with a
result schema, and waits on the WorkItem. The Workspace completes the
WorkItem its delegation created with a value; a value outside the schema is
refused and the WorkItem stays active until a conforming value arrives.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import WorkItemId
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_RETURNS = {
    "type": "object",
    "properties": {"total": {"type": "integer"}},
    "required": ["total"],
}


async def _requests_settle(inference: QueuedInferenceServer) -> None:
    assert await anyio.to_thread.run_sync(
        inference.all_scripted_responses_sent.wait,
        RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted id of the delegated WorkItem is inserted into the fixed completion program.",
)
@pytest.mark.anyio
async def test_a_delegated_task_returns_its_result_to_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Ready.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Count invoices on request",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("invoice-counter"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            await _requests_settle(inference)

            key = "count-march"
            work_item_id = short_id_from_digest(
                ObjectKind.WORK_ITEM,
                derive_intent_digest("work.delegate.operator", context, key),
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Count the March invoices.",
                    f"item = me.get({work_item_id!r})\n"
                    "try:\n"
                    "    await item.complete(result={'total': 'twelve'})\n"
                    "except Exception as refused:\n"
                    "    print(type(refused).__name__)\n"
                    "listed = me.agentdir / 'march.csv'\n"
                    "listed.write_text('12 rows')\n"
                    "await item.complete(result={'total': 12}, files=[listed])",
                )
            )
            inference.enqueue_response("Counted.")

            delegated = await host.http.post(
                f"/api/v1/contexts/{context}/work-items",
                json={"task": "Count the March invoices", "returns": _RETURNS},
                headers=headers(key, key),
            )
            assert delegated.status_code == 200, delegated.text
            assert delegated.json() == {
                "context_id": context,
                "work_item_id": work_item_id,
            }
            again = await host.http.post(
                f"/api/v1/contexts/{context}/work-items",
                json={"task": "Count the March invoices", "returns": _RETURNS},
                headers=headers(key, key),
            )
            assert again.json() == delegated.json()

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                ended = await host.sdk.contexts.work_item(
                    ContextId(context), work_item_id, wait=True
                )
            assert isinstance(ended, Success), ended
            view = ended.unwrap()
            assert (view.phase, view.outcome, view.result) == (
                "completed",
                "completed",
                {"total": 12},
            )
            assert list(view.files) == ["march.csv"]

            # The view shows the last end: one that is cancelled has no value.
            inference.enqueue_response(
                execute_python_turn(
                    "Take the count back.",
                    f"item = me.get({work_item_id!r})\n"
                    "await item.reopen()\n"
                    "await item.cancel(note='The month is not over')",
                )
            )
            inference.enqueue_response("Taken back.")
            await post_directed_message(host, context, "March is not over yet")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda now: now.work_item(WorkItemId(work_item_id)).phase
                is WorkPhase.CANCELLED,
                what="the item to be cancelled",
            )
            last = await host.sdk.contexts.work_item(ContextId(context), work_item_id)
            assert isinstance(last, Success), last
            view = last.unwrap()
            assert (view.outcome, view.result, view.note, view.files) == (
                "abandoned",
                None,
                "The month is not over",
                [],
            )
            # The earlier end is still in the history of the item.
            first, _second = state.ends_of(WorkItemId(work_item_id))
            assert first.returned is not None
            assert first.returned.value == {"total": 12}


@pytest.mark.anyio
async def test_a_delegation_with_an_invalid_result_schema_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Ready.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Count invoices on request",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("invoice-counter"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            await _requests_settle(inference)
            refused = await host.http.post(
                f"/api/v1/contexts/{context}/work-items",
                json={"task": "Count", "returns": {"type": "not-a-type"}},
                headers=headers("bad-schema", "bad-schema"),
            )
            assert refused.status_code in {400, 409, 422}, refused.text


@pytest.mark.anyio
async def test_an_idle_agent_that_owns_open_work_is_reminded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ("Ready.",)) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Count invoices on request",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("invoice-counter"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            await _requests_settle(inference)

            # The task arrives; the model answers in words and goes idle with
            # the WorkItem still open, then is reminded of it exactly once.
            inference.enqueue_response("I will count them later.")
            inference.enqueue_response("Still on my list.")
            delegated = await host.http.post(
                f"/api/v1/contexts/{context}/work-items",
                json={"task": "Count the March invoices"},
                headers=headers("count-later", "count-later"),
            )
            assert delegated.status_code == 200, delegated.text
            await _requests_settle(inference)
            reminded = inference.request_count
            await anyio.sleep(2)
            assert inference.request_count == reminded
            view = await host.http.get(
                f"/api/v1/contexts/{context}/work-items/"
                f"{delegated.json()['work_item_id']}"
            )
            assert view.json()["phase"] == "active"
