"""A worker's default memory write lands in the store of its workspace."""

from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
    wait_for_store_outcome,
)
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    configure_local_provider,
    execute_python_turn,
    return_expression,
)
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
    parent_turn = execute_python_turn(
        "Delegate the note to a worker.",
        'worker = await agents.create("Record the deploy window")\n'
        'await worker.send("Record the deploy window")\n'
        "worker_id = str(worker.context_id)\n"
        'report = {"worker": worker_id}\n' + return_expression("report"),
    )
    child_turn = execute_python_turn(
        "Record the fact in workspace memory.",
        'written = await wiki.write("deploy-window.md", "insight", '
        '"Deploy window", "Releases run Tuesday 09:00-11:00 UTC.", '
        'description="When releases may run", scope="workspace")\n'
        "worker_id = str(me.context_id)\n"
        'report = {"written": written, "worker": worker_id}\n'
        + return_expression("report"),
    )
    parent_read_turn = execute_python_turn(
        "Read the worker's note from the workspace store.",
        'note = await wiki.read("deploy-window.md", context=me.get(me.context_id))\n'
        "workspace_id = str(me.context_id)\n"
        'report = {"content": note["content"], "workspace": workspace_id}\n'
        + return_expression("report"),
    )
    inference = GoalRoutedInferenceServer((parent_turn, parent_read_turn))
    inference.enqueue_for("Record the deploy window", child_turn)
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep the deploy window",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("worker-memory"),
            )
            assert isinstance(created, Success), created
            workspace_id = SdkContextId(created.unwrap().context_id)
            result = await wait_for_store_completion(host.store_root, workspace_id)
            assert isinstance(result, Success), result
            delegated = result.unwrap().output
            assert isinstance(delegated, dict), delegated
            worker_id = delegated["worker"]
            assert isinstance(worker_id, str), delegated
            assert worker_id != workspace_id.root
            worker = await wait_for_store_outcome(store_root, ContextId(worker_id))
            written = worker.output
            assert isinstance(written, dict), worker
            assert written["worker"] == worker_id != workspace_id.root
            await converse(host, workspace_id.root, "Read the deploy window note.")
            read = await wait_for_store_outcome(
                store_root, ContextId(workspace_id.root)
            )
            report = read.output
            assert isinstance(report, dict), read
            assert report["workspace"] == workspace_id.root
            assert report["content"] == "Releases run Tuesday 09:00-11:00 UTC."
            stored = (
                context_workspace_root(store_root, ContextId(workspace_id.root))
                / "memory"
                / "deploy-window.md"
            )
            assert stored.is_file()
            worker_store = (
                context_workspace_root(store_root, ContextId(worker_id))
                / "memory"
                / "deploy-window.md"
            )
            assert not worker_store.exists() or worker_store == stored
