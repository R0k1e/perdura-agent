"""The Context directory projects each Context's latest recorded Step activity."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_RECORD_ACTIVITY = execute_python_turn(
    "Recording one Step for the Context activity directory.",
    return_expression('{"recorded": True}'),
)


async def test_context_directory_projects_newest_step_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_RECORD_ACTIVITY, _RECORD_ACTIVITY)
    ):
        async with open_lane_host(store_root) as host:
            first_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Record activity in the first Context.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("context-activity-first"),
            )
            assert isinstance(first_result, Success), first_result
            first_context = ContextId(first_result.unwrap().context_id)
            first_completion = await wait_for_store_completion(
                host.store_root, SdkContextId(first_context)
            )
            assert isinstance(first_completion, Success), first_completion
            assert first_completion.unwrap().output == {"recorded": True}

            second_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Record activity in the second Context.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("context-activity-second"),
            )
            assert isinstance(second_result, Success), second_result
            second_context = ContextId(second_result.unwrap().context_id)
            second_completion = await wait_for_store_completion(
                host.store_root, SdkContextId(second_context)
            )
            assert isinstance(second_completion, Success), second_completion
            assert second_completion.unwrap().output == {"recorded": True}

            response = await host.http.get(
                "/ui-api/v1/workspaces",
                headers={"X-Request-ID": "context-activity-directory"},
            )
            original_pending_requests = LocalOperatorContextReads.pending_requests

            async def unavailable_during_projection(reader, call, state):
                if state.record.context_id == first_context:
                    raise ContextRuntimeUnavailableError(first_context)
                return await original_pending_requests(reader, call, state)

            monkeypatch.setattr(
                LocalOperatorContextReads,
                "pending_requests",
                unavailable_during_projection,
            )
            partial_response = await host.http.get("/ui-api/v1/workspaces")
            sibling_response = await host.http.get(
                f"/ui-api/v1/contexts/{second_context}"
            )

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    by_id = {item["context_id"]: item for item in items}
    first_item = by_id[str(first_context)]
    second_item = by_id[str(second_context)]
    for item in (first_item, second_item):
        assert item["active_work_item_count"] == 0
        assert item["result_head_count"] == 0
        assert item["contextual_preview"] is None
    assert first_item["latest_activity_at"] is not None
    assert second_item["latest_activity_at"] is not None
    assert second_item["latest_activity_at"] > first_item["latest_activity_at"]
    assert partial_response.status_code == 200, partial_response.text
    partial_items = {
        item["context_id"]: item for item in partial_response.json()["items"]
    }
    unavailable = partial_items[str(first_context)]
    assert unavailable["availability"] == "unavailable"
    assert unavailable["unavailable_reason"]
    assert unavailable["result_head_count"] is None
    assert unavailable["active_work_item_count"] is None
    assert unavailable["contextual_preview"] is None
    assert partial_items[str(second_context)]["availability"] == "available"
    assert sibling_response.status_code == 200, sibling_response.text


async def test_failed_step_activity_keeps_failure_separate_from_agent_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "failed-step-instance"
    note = "Setup verification succeeded."
    failing_code = f"print({note!r})\nraise ValueError('verification_probe')"
    failed_turn = (
        code_tool_turn(note, failing_code, title=note)
        if native_execution()
        else execute_python_turn(note, failing_code)
    )
    async with scripted_inference(
        store_root, monkeypatch, (failed_turn, _RECORD_ACTIVITY)
    ):
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Exercise a failed verification step.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("failed-step-activity"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            completed = await wait_for_store_completion(
                host.store_root, SdkContextId(context_id)
            )
            assert isinstance(completed, Success), completed
            response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/activity")
            assert response.status_code == 200, response.text
            outcome = next(
                item
                for item in response.json()["items"]
                if item["kind"] == "code_run_outcome"
            )
            assert outcome["title"] == note
            assert outcome["terminal"]["status"] == "failed"
            error = outcome["terminal"]["error"]
            if native_execution():
                assert error["exception_type"] == "ValueError"
                assert "verification_probe" in error["summary"]
                assert "ValueError: verification_probe" in error["traceback"]
                assert "line 2" in error["traceback"]
            else:
                assert error["category"] == "execution_failed"
                assert error["location"]


async def test_personal_context_reads_the_seeded_display_name_and_current_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            owner = personal.json()["context_id"]
            path = f"/ui-api/v1/contexts/{owner}"

            async def read_title(expected: str) -> int:
                detail = await host.http.get(path)
                assert detail.status_code == 200, detail.text
                assert detail.json()["title"] == expected

                agent = await host.http.get("/ui-api/v1/personal-context")
                assert agent.status_code == 200, agent.text
                assert agent.json()["title"] == expected

                attention = await host.http.get("/ui-api/v1/attention")
                assert attention.status_code == 200, attention.text
                sources = {
                    item["context_id"]: item for item in attention.json()["sources"]
                }
                assert sources[owner]["title"] == expected
                return detail.json()["revision"]

            revision = await read_title("Perdura")
            renamed = await host.http.patch(
                path,
                json={"expected_revision": revision, "title": "Current title"},
                headers={"Idempotency-Key": "rename-personal-context"},
            )
            assert renamed.status_code == 200, renamed.text
            await read_title("Current title")
