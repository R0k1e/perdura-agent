"""Two waits on one delegated WorkItem both take its end, which is used once."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    configure_local_provider,
)
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.syscall import OperationPhase
from perdura.kernel.communication.models import TextMessageContent
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = pytest.mark.contract_family("runtime.execution")


async def test_each_of_two_waits_takes_the_end_of_delegated_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        with DelegatedWorkInference(
            "Workspace ready.",
            tasks={
                "Check invoice 42": f"invoice = web.download({origin.url('/gated?count=2')!r}, timeout=45)\n"
                "await invoice\n"
                "await item.complete()\n"
                "item.phase"
            },
        ) as inference:
            await configure_local_provider(tmp_path, inference.port, monkeypatch)
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                personal = await personal_context_id(host)
                created = (
                    await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Review invoices",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID, mcp_servers=[]
                            ),
                        ),
                        idempotency_key=IdempotencyKey("await-delegated-workspace"),
                    )
                ).unwrap()
                workspace = str(created.context_id)
                server = host_server_state(host.app)
                await wait_for_context_state(
                    server,
                    context_id=workspace,
                    predicate=lambda state: bool(state.inference_facts)
                    and state.inference_facts[-1].phase in SETTLED_PHASES,
                    what="the Workspace to finish opening",
                )
                inference.load(
                    (
                        code_tool_turn(
                            "Delegate invoice verification and await the resulting WorkItem.",
                            "from pathlib import Path\n"
                            "from perdura.abi.tool.agent_handle import AgentHandle\n"
                            f"workspace = AgentHandle(context_id={workspace!r})\n"
                            "Path('invoice-note.txt').write_text('Verify the amount and date.')\n"
                            "child = await workspace.delegate('Check ' + 'invoice 42', files=['invoice-note.txt'])\n"
                            "import asyncio\n"
                            "async def ended():\n"
                            "    await child\n"
                            "    return child.phase\n"
                            "await asyncio.gather(ended(), ended())",
                            background=True,
                        ),
                        "I delegated the invoice check.",
                    )
                )
                await post_directed_message(
                    host, personal, "Delegate invoice verification"
                )
                workspace_waiting = await wait_for_context_state(
                    server,
                    context_id=workspace,
                    predicate=lambda state: any(
                        op.request.name == "operation.result.read"
                        and op.phase is OperationPhase.EXECUTING
                        for op in state.operations
                    )
                    or bool(state.code_run_ends),
                    what="the Workspace to start its delegated WorkItem",
                )
                assert workspace_waiting.running_code, workspace_waiting.code_run_ends
                (child_item,) = workspace_waiting.work_items
                assert child_item.goal == "Check invoice 42"
                forwarded = next(
                    msg
                    for msg in workspace_waiting.messages
                    if isinstance(msg.content, TextMessageContent)
                    and msg.content.text == "Check invoice 42"
                )
                assert tuple(file.name for file in forwarded.attachments) == (
                    "invoice-note.txt",
                )
                inference.load(
                    (
                        "The delegated work has finished.",
                        "Invoice verification is complete.",
                    )
                )
                waiting = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: sum(
                        op.request.name == "work.await_completion"
                        and op.phase is OperationPhase.EXECUTING
                        for op in state.operations
                    )
                    == 2
                    or bool(state.code_run_ends),
                    what="both Personal waits on the active Workspace WorkItem",
                )
                assert waiting.running_code, waiting.code_run_ends
                origin.release.set()
                done = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: bool(state.code_run_ends),
                    what="the same Personal CodeRun to receive the Workspace terminal",
                )
                assert done.code_run_ends[-1].claim == waiting.running_code[0]
                assert (
                    done.code_run_ends[-1].value_excerpt == "['completed', 'completed']"
                )
                # Each settled CodeRun wakes its Context for one closing reply;
                # those wakes are admitted after the CodeRun settles.
                await inference.await_script_consumed()
                for context_id in (workspace, personal):
                    await wait_for_context_state(
                        server,
                        context_id=context_id,
                        predicate=lambda state: not state.running_code
                        and bool(state.inference_facts)
                        and all(
                            fact.phase in SETTLED_PHASES
                            for fact in state.inference_facts
                        ),
                        what="the delegation's Runs to settle",
                    )
                after = await wait_for_context_state(
                    server,
                    context_id=personal,
                    predicate=lambda state: not state.running_code,
                    what="Personal to be at rest",
                )
                (taken,) = [
                    item
                    for item in after.inputs
                    if item.name == "work.delegation_settled"
                ]
                assert taken.claimed_by is not None
                assert taken.claimed_by.kind is InputClaimKind.CODE
                assert [
                    op.result.value["claimed_input"]
                    for op in after.operations
                    if op.request.name == "work.await_completion"
                    and op.result is not None
                    and isinstance(op.result.value, dict)
                ] == [str(taken.source_message_id)] * 2
