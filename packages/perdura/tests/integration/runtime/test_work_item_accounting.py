"""Work mutations and continuation produce exact owner-local accounting."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.kernel.inbox.inputs import is_opening_input
from perdura.primitive.identities import ContextId, PrincipalId, RequestId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_TURNS = (
    execute_python_turn("Set up the observation.", "marker = 1"),
    execute_python_turn(
        "Start the first item.",
        'first = await work.create("First item", refs=[opening_request], done_when="The first check finished.")\n'
        "await first.start()",
        opening_reference=True,
    ),
    execute_python_turn("Finish the first item.", "await first.complete()"),
    execute_python_turn(
        "Start the second item.",
        'second = await work.create("Second item", refs=[opening_request], done_when="The second check finished.")\n'
        "await second.start()",
        opening_reference=True,
    ),
    execute_python_turn(
        "Finish the second item.",
        "await second.complete()\n" + return_expression("True"),
    ),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script creates and settles two WorkItems and records literal code results; it launches no process or dependency installation.",
)
async def test_work_item_usage_reconciles_two_items_and_unassigned_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    call = BoundaryCallContext(
        request_id=RequestId("work-accounting"),
        principal_id=PrincipalId("operator"),
        source_plane=BoundarySourcePlane.DASHBOARD,
        capabilities=frozenset(),
        trace_context=BoundaryTraceContext(),
    )
    async with scripted_inference(root, monkeypatch, _TURNS):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Complete two independent items.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("two-items"),
            )
            assert isinstance(created, Success), created
            context_id = ContextId(created.unwrap().context_id)
            server = host_server_state(host.app)
            state = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda snapshot: run_outcome(snapshot).status
                is not RunOutcomeStatus.PENDING,
                what="both Work items and the workspace goal to finish",
            )
            assert len(state.work.items) == 2
            first, second = (item.work_item_id for item in state.work.items)
            # The opening citation is the first inference's own input.
            opening = state.code_runs.admissions[0].origin.input_message_id
            assert is_opening_input(state, opening)
            assert all(
                tuple(ref.message_id for ref in item.refs) == (opening,)
                for item in state.work.items
            )
            scopes = (
                tuple(code.work_item_ids for code in state.code_runs.records)
                if native_execution()
                else tuple(step.work_item_ids for step in state.steps)
            )
            assert scopes == ((), (first,), (first,), (second,), (second,))
            result = await server.services.contexts.work_item_accounting(
                call, context_id
            )
            assert isinstance(result, Success), result
            accounting = result.unwrap()
            buckets = {bucket.work_item_ids: bucket for bucket in accounting.buckets}
            expected_counts = {(): 1, (first,): 2, (second,): 2}
            if native_execution():
                # The final model response serves both items, but submits no
                # CodeRun. Its charge belongs to a distinct shared bucket.
                closing_turn = state.code_runs.turns[-1]
                assert closing_turn.code_run_id is None
                assert set(closing_turn.work_item_ids) == {first, second}
                expected_counts[closing_turn.work_item_ids] = 0
                closing_tokens = buckets[
                    closing_turn.work_item_ids
                ].spend.usage.input_tokens
                assert closing_tokens is not None and closing_tokens > 0
            assert {
                scope: total.code_run_count for scope, total in buckets.items()
            } == expected_counts
            summary_result = await server.services.contexts.read(
                call, server.services.contexts.queries.summary, context_id
            )
            assert isinstance(summary_result, Success), summary_result
            summary = summary_result.unwrap()
            assert accounting.total.code_run_count == summary.code_run_count
            assert accounting.total.spend.usage.input_tokens == summary.input_tokens
            assert accounting.total.spend.usage.output_tokens == summary.output_tokens
            assert accounting.total.spend.total_cost == summary.cost
            assert accounting.total.elapsed_seconds == pytest.approx(
                summary.elapsed_seconds
            )
            assert accounting.total.executing_seconds > 0
            for field in ("elapsed_seconds", "executing_seconds", "waiting_seconds"):
                assert sum(
                    getattr(bucket, field) for bucket in buckets.values()
                ) == pytest.approx(getattr(accounting.total, field))

        async with open_lane_host(root) as reopened:
            recovered = await host_server_state(
                reopened.app
            ).services.contexts.work_item_accounting(call, context_id)
            assert isinstance(recovered, Success), recovered
            assert recovered.unwrap().buckets == accounting.buckets
