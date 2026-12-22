"""Addressable communication and files never expose internal execution keys."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_EXECUTION_ID_FIELDS = frozenset(
    {
        "run_id",
        "owner_run_id",
        "source_run_id",
        "origin_run_id",
        "registered_by_run_id",
        "inference_id",
        "owner_inference_id",
        "source_inference_id",
        "origin_inference_id",
        "registered_by_inference_id",
    }
)


def _execution_identity_locations(value: object, path: str = "") -> list[str]:
    if isinstance(value, dict):
        return [f"{path}.{key}" for key in value if key in _EXECUTION_ID_FIELDS] + [
            location
            for key, nested in value.items()
            for location in _execution_identity_locations(nested, f"{path}.{key}")
        ]
    if isinstance(value, list):
        return [
            location
            for index, nested in enumerate(value)
            for location in _execution_identity_locations(nested, f"{path}[{index}]")
        ]
    return []


async def test_public_and_agent_reads_keep_execution_evidence_on_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "evidence-planes"
    turn = code_tool_turn(
        "Replying and reading the addressable Channel projection.",
        "received = await me.dashboard.messages()\n"
        'request = next(row for row in received["messages"] if row["data"].get("text") == "Read the retained reply")\n'
        'await me.get(request["message_id"]).reply("retained reply")\n'
        "page = await me.dashboard.messages()\n"
        'execution_fields = {"run_id", "owner_run_id", "origin_run_id", "source_run_id", "inference_id", "owner_inference_id", "origin_inference_id", "source_inference_id"}\n'
        "def execution_keys(value):\n"
        "    if isinstance(value, dict):\n"
        "        return [key for key in value if key in execution_fields] + "
        "[key for nested in value.values() for key in execution_keys(nested)]\n"
        "    if isinstance(value, list):\n"
        "        return [key for nested in value for key in execution_keys(nested)]\n"
        "    return []\n"
        "assert execution_keys(page) == [], page",
    )
    async with scripted_inference(root, monkeypatch, (turn, "Evidence verified.")):
        async with open_lane_host(root) as host:
            context_id = await permitted_personal_context(host)
            execution_id = await converse(host, context_id, "Read the retained reply")
            state = await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            (code_run,) = state.code_runs.settled
            assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.traceback
            assert not state.steps
            channel_id = operator_channel_id(ContextId(context_id))
            channel_path = f"/api/v1/contexts/{context_id}/channels/{channel_id}"
            for path in (
                f"{channel_path}/messages",
                f"/api/v1/contexts/{context_id}/files/roots",
                f"/api/v1/contexts/{context_id}/files/tree",
            ):
                response = await host.http.get(path)
                assert response.status_code == 200, response.text
                assert _execution_identity_locations(response.json()) == [], path
            evidence = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            assert evidence.status_code == 200, evidence.text
            retained_execution_ids = {
                message["meta"]["origin"]["inference_id"]
                for message in evidence.json()["messages"]
                if message["meta"]["origin"] is not None
            }
            assert execution_id in retained_execution_ids


async def test_registered_public_schema_is_closed_over_context_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "schema-planes"
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            response = await host.http.get("/api/v1/openapi.json")
            assert response.status_code == 200, response.text
            schema = response.json()
            assert _execution_identity_locations(schema) == []
            execution_routes = [
                path
                for path in schema["paths"]
                if "/inferences" in path or "/code-runs" in path
            ]
            assert execution_routes == []
