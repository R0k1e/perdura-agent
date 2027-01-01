"""A worker's default memory write lands in the store of its workspace."""

from pathlib import Path

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
    wait_for_store_outcome,
)
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    input_text,
    request_text,
    return_expression,
    scripted_inference,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    InferencePhase,
    inference_public_id,
)
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed delegation, workspace memory write and read scripts quote only a literal activation text; they start no process or install.",
)
@pytest.mark.anyio
async def test_a_worker_writes_workspace_memory_its_workspace_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    activation_text = "Record the deploy window now."
    read_text = "Read the deploy window note."
    parent_turn = execute_python_turn(
        "Delegate the note to a worker.",
        'worker = await agents.create("Store project facts in shared workspace memory.")\n'
        f"activation = await worker.send({activation_text!r})\n"
        "worker_id = str(worker.context_id)\n"
        'report = {"worker": worker_id, "activation_id": activation.message_id}\n'
        + return_expression("report"),
    )
    child_turn = execute_python_turn(
        "Record the fact in workspace memory.",
        'written = await wiki.write("deploy-window.md", type="insight", '
        'title="Deploy window", content="Releases run Tuesday 09:00-11:00 UTC.", '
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
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        opening = r"{\"opening\": {\"message_id\""
        inference.answer_when(rf":\n{activation_text}", child_turn)
        inference.answer_when(opening, parent_turn)
        inference.answer_when(opening, "Ready for the Workspace's request.")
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
            activation_id = MessageId(str(delegated["activation_id"]))
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=worker_id,
                predicate=lambda state: any(
                    item.origin.input_message_id == activation_id
                    and item.lifecycle is not None
                    and item.lifecycle.phase is InferencePhase.SUCCEEDED
                    for item in state.inferences
                ),
                what="the worker to settle the exact activation Message",
            )
            (activated,) = (
                item
                for item in observed.inferences
                if item.origin.input_message_id == activation_id
                and item.lifecycle is not None
            )
            (code,) = observed.code_runs_of(inference_public_id(activated.origin))
            settlement = observed.code_run_end(code.code_run_id)
            assert settlement is not None
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
            assert observed.work_items == ()
            asked = next(
                payload
                for payload in inference.received_payloads
                if rf":\n{activation_text}" in input_text(payload)
            )
            assert request_text(asked).count(activation_text) == 1
            worker = await wait_for_store_outcome(store_root, ContextId(worker_id))
            written = worker.output
            assert isinstance(written, dict), worker
            assert written["worker"] == worker_id != workspace_id.root
            inference.enqueue_response(parent_read_turn)
            await converse(host, workspace_id.root, read_text)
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
