"""A worker's default memory write lands in the store of its workspace."""

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_result
from helpers.conversation_runs import permitted_personal_context
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
async def test_a_worker_writes_workspace_memory_its_workspace_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Delegate the note to a worker.",
            'worker = await agents.create("Record the deploy window", returns=dict)\n'
            "await suspend()",
        ),
        execute_python_turn(
            "Record the fact in workspace memory.",
            'written = await wiki.write("deploy-window.md", "insight", '
            '"Deploy window", "Releases run Tuesday 09:00-11:00 UTC.", '
            'description="When releases may run")\n'
            'report = {"written": written, "worker": str(me.context.context_id)}',
        ),
        execute_python_turn("Return the write.", "return report"),
        execute_python_turn(
            "Read the worker's note from the workspace store.",
            "report = await worker.result()\n"
            'note = await wiki.read((me.workspace / "memory") / "deploy-window.md")\n'
            'report["content"] = note["content"]\n'
            'report["workspace"] = str(me.context.context_id)',
        ),
        execute_python_turn("Return what the workspace read.", "return report"),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Keep the deploy window",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("worker-memory"),
            )
            assert isinstance(created, Success), created
            workspace_id = SdkContextId(created.unwrap().context_id)
            result = await wait_for_context_result(host.sdk, workspace_id)
            assert isinstance(result, Success), result
            report = result.unwrap().output
            assert isinstance(report, dict), report
            assert report["workspace"] == workspace_id.root
            assert report["worker"] != workspace_id.root
            assert report["content"] == "Releases run Tuesday 09:00-11:00 UTC."
            stored = (
                context_workspace_root(store_root, ContextId(workspace_id.root))
                / "memory"
                / "deploy-window.md"
            )
            assert stored.is_file()
            worker_store = (
                context_workspace_root(store_root, ContextId(report["worker"]))
                / "memory"
                / "deploy-window.md"
            )
            assert not worker_store.exists() or worker_store == stored
