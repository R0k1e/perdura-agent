"""Addressable communication and files never expose internal execution keys."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_EXECUTION_ID_FIELDS = frozenset(
    {"run_id", "owner_run_id", "source_run_id", "origin_run_id", "registered_by_run_id"}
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
    root = tmp_path / "evidence-planes"
    turn = execute_python_turn(
        "Replying and reading the addressable Channel projection.",
        'await me.mailbox[0][0].reply("retained reply")\n'
        "page = await me.dashboard.messages()\n"
        'execution_fields = {"run_id", "owner_run_id", "origin_run_id", "source_run_id"}\n'
        "def execution_keys(value):\n"
        "    if isinstance(value, dict):\n"
        "        return [key for key in value if key in execution_fields] + "
        "[key for nested in value.values() for key in execution_keys(nested)]\n"
        "    if isinstance(value, list):\n"
        "        return [key for nested in value for key in execution_keys(nested)]\n"
        "    return []\n"
        "assert execution_keys(page) == [], page\nreturn",
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            context_id = await permitted_personal_context(host)
            execution_id = await converse(host, context_id, "Read the retained reply")
            state = await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            assert state.steps[0].terminal is not None
            assert state.steps[0].terminal.kind is StepTerminalKind.COMPLETED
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
                message["meta"]["origin"]["run_id"]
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
            execution_routes = [path for path in schema["paths"] if "/runs/" in path]
            assert execution_routes == []


async def test_agent_reference_receipt_keeps_exact_execution_provenance_on_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "reference-planes"
    turn = execute_python_turn(
        "Attaching an authorized export as a Context reference.",
        "from perdura.abi.context import ReferenceMode\n"
        "reference = await me.context.attach_reference(\n"
        '    me.context, resource="retained-export", mode=ReferenceMode.LIVE\n'
        ")\n"
        'assert reference["origin_context_id"] == me.context.context_id\n'
        'execution_fields = {"run_id", "origin_run_id", "owner_run_id"}\n'
        "assert set(reference) & execution_fields == set(), reference\nreturn",
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            context_id = await permitted_personal_context(host)
            uploaded = await host.http.post(
                f"/api/v1/contexts/{context_id}/upload",
                files={"file": ("reference.txt", b"retained content", "text/plain")},
                headers=headers("reference-upload", "reference-upload"),
            )
            assert uploaded.status_code == 200, uploaded.text
            published = await host.http.post(
                f"/ui-api/v1/contexts/{context_id}/exports",
                json={
                    "export_id": "retained-export",
                    "resource_id": uploaded.json()["resource_id"],
                    "expected_version": None,
                    "label": "Retained export",
                },
                headers=headers("reference-publish", "reference-publish"),
            )
            assert published.status_code == 200, published.text
            execution_id = await converse(
                host, context_id, "Attach the retained export"
            )
            state = await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            assert state.steps[0].terminal is not None
            assert state.steps[0].terminal.kind is StepTerminalKind.COMPLETED
            evidence = await host.http.get(f"/ui-api/v1/contexts/{context_id}/exports")
            assert evidence.status_code == 200, evidence.text
            (reference,) = evidence.json()["references"]
            assert reference["origin_run_id"] == execution_id
