"""Context reporting observes the goal and accumulated work across executions."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
async def test_context_reporting_records_valueless_goal_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "report"
    turn = execute_python_turn(
        "Answering current work.",
        'await me.mailbox[me.step][0].reply("done")\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            # Personal's own goal never settles, so the valueless completion is
            # read from a workspace the person created without a return shape.
            await personal_context_id(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Answers"},
                headers=headers("valueless-workspace", "valueless-workspace"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            await post_directed_message(host, context_id, "Answer this")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.steps)
                and snapshot.runs[-1].settled_at is not None,
                what="the work to end without a function value",
            )
            response = await host.http.get(
                f"/api/v1/contexts/{context_id}/completion",
                params={"wait_for_result": True},
            )
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["status"] == "returned"
            assert report["execution_status"] == "idle"
            assert report["output"] is None
            assert report["error"] is None
            assert report["own_step_count"] == len(state.steps)
            assert report["step_count"] == len(state.steps)
            assert report["active_duration_ms"] >= 0
            assert report["duration_ms"] >= 0
            assert report["usage"]["total_tokens"] > 0
            assert report["changed_files"] == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs only return a literal JSON object or finish without a value; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind,programs,expected",
    (
        ("json", ('value = {"answer": 42}\nreturn value',), {"answer": 42}),
        # The default contract returns a JSON value: a valueless return is
        # refused and the Context answers on its next Step.
        ("valueless-refused", ("return", 'return {"answer": 42}'), {"answer": 42}),
    ),
)
async def test_public_creation_default_return_takes_a_json_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    programs: tuple[str, ...],
    expected: object,
) -> None:
    root = tmp_path / kind
    async with scripted_inference(
        root,
        monkeypatch,
        tuple(
            execute_python_turn("Complete this public Context.", program)
            for program in programs
        ),
    ) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Complete the public creation return contract",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey(f"default-return-{kind}"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            response = await host.http.get(
                f"/api/v1/contexts/{context_id}/completion",
                params={"wait_for_result": True},
            )
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["status"] == "returned", report
            assert report["output"] == expected
            assert report["error"] is None
            assert inference.request_count == len(programs)
