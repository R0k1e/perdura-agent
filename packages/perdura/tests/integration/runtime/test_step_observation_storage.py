"""Retained Step evidence reconstructs independent compact observations."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.context_definitions import context_message_registry
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.primitive.identities import ContextId, LogPosition
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]


async def test_one_changed_variable_restores_the_full_step_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Seed the workspace.",
            """(
    stable_00, stable_01, stable_02, stable_03, stable_04, stable_05,
    stable_06, stable_07, stable_08, stable_09, stable_10, stable_11,
    stable_12, stable_13, stable_14, stable_15, stable_16, stable_17,
    stable_18, stable_19, stable_20, stable_21, stable_22, stable_23,
) = range(24)
value = "old" """,
        ),
        execute_python_turn("Change one variable.", 'value = "new"\nreturn True'),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Change one public value and finish.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("observation-delta"),
            )
            assert isinstance(created, Success), created
            context_id = ContextId(created.unwrap().context_id)
            live = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING,
                what="the second Step to settle",
            )
            assert len(live.steps) == 2
    log = await SQLiteMessageLog.open_read_only(
        context_store_path(root, context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
    )
    try:
        raw = await log.read_history(after=LogPosition(0), limit=100)
        exits = [
            record
            for record in raw.records
            if record.message_name == STEP_EXIT_RECORDED
        ]
        assert len(exits) == 2
        data = exits[1].data
        assert isinstance(data, dict)
        execution = data["execution"]
        assert isinstance(execution, dict)
        observations = execution["observations"]
        assert isinstance(observations, dict)
        for key in ("namespace", "runtime"):
            patch = observations[key]
            assert isinstance(patch, dict)
            assert patch["base"] == exits[0].message_id
        namespace = observations["namespace"]
        assert isinstance(namespace, dict)
        edits = namespace["edits"]
        assert isinstance(edits, list)
        paths = [edit["path"] for edit in edits if isinstance(edit, dict)]
        changed_variables = {
            path[1] for path in paths if path and path[0] == "variables"
        }
        assert len(changed_variables) == 1
        after = await log.get(exits[1].message_id)
        assert after is not None
        fact = after[2].data
        assert isinstance(fact, StepExitRecorded)
        assert fact.execution == live.steps[1].execution
        restored = assemble_context_state(await log.read_complete_state())
        assert restored.steps == live.steps
    finally:
        await log.close()
