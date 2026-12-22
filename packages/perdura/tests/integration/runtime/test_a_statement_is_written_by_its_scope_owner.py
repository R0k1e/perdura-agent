"""Agent settings statements are owned by their Context."""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from perdura.abi.execution.run_phase import RunPhase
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

_TIMEZONE = "Europe/Paris"
_CONTEXT_ID_EXPRESSION = (
    "me.context_id" if native_execution() else "me.context.context_id"
)

_WRITE_CONTEXT_SETTING = execute_python_turn(
    "State a setting for this Context.",
    f"""from perdura.abi.execution.context import ExecutionContextSettingsPatch

await workspace.settings.configure(
    ExecutionContextSettingsPatch(user_timezone={_TIMEZONE!r}),
    reason="state the Context's timezone",
)""",
)

_READ_CONTEXT_SETTING = execute_python_turn(
    "Read the setting written by the previous Step.",
    "settings = await workspace.settings.read()\n"
    "report = {\n"
    f'    "context_id": str({_CONTEXT_ID_EXPRESSION}),\n'
    '    "timezone": settings["user_timezone"],\n'
    "}\n" + return_expression("report"),
)


@pytest.mark.asyncio(loop_scope="session")
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued program configures a fixed timezone and reads its owning Context identity and setting; it launches no process or dependency acquisition.",
)
async def test_an_agent_statement_is_owned_by_its_context(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    programs = (_WRITE_CONTEXT_SETTING, _READ_CONTEXT_SETTING)
    lane_inference.load(programs)
    state = host_server_state(host.app)
    started = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="set and read the timezone for this Context",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:context-statement"),
    )
    assert isinstance(started, Success), started
    receipt = started.unwrap()
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=receipt.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.SUCCEEDED
            or snapshot.runs[-1].phase in {RunPhase.FAILED, RunPhase.CANCELLED}
            or run_outcome(snapshot).status is not RunOutcomeStatus.PENDING
        ),
        what="Context execution to reach SUCCEEDED",
    )
    assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, execution_state.runs[
        -1
    ]
    result = await wait_for_store_completion(
        host.store_root, ContextId(receipt.context_id)
    )
    assert isinstance(result, Success), result
    assert result.unwrap().status is RunOutcomeStatus.RETURNED

    report = result.unwrap().output
    assert isinstance(report, dict)
    assert report["context_id"] == receipt.context_id
    timezone = report["timezone"]
    assert timezone == _TIMEZONE
    settings = await host.http.get(f"/ui-api/v1/contexts/{receipt.context_id}/settings")
    assert settings.status_code == 200, settings.text
    [field] = [
        item
        for item in settings.json()["fields"]
        if item["key"] == "profile.user_timezone"
    ]
    assert field["effective_value"] == _TIMEZONE
    assert field["local_value"] == _TIMEZONE
    assert field["origin"]["context_id"] == receipt.context_id


pytestmark = pytest.mark.contract_family("runtime.execution")
