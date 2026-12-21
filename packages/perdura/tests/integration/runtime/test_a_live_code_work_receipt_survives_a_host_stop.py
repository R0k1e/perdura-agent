"""A restarted Host can read the receipt of an interrupted native CodeRun."""

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import pytest
from helpers.context_definitions import context_message_registry
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.current_state import assemble_current_context_state
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.primitive.identities import ContextId, WorkItemId
from pydantic import BaseModel, ConfigDict

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_GOAL = "Keep this unfinished report"
_PROGRAM = (
    "import asyncio\n"
    f"item = await work.create({_GOAL!r}, done_when='The report is delivered.')\n"
    "await item.start()\n"
    "await asyncio.sleep(120)\n"
    "await item.complete()"
)


class _RunningWork(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId
    code_run_id: CodeRunId


def _stop_while_code_works(root: Path, connection: Connection, cut: str) -> None:
    assert cut == "work-started"

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
            async with scripted_inference(
                root,
                monkeypatch,
                (
                    code_tool_turn("Start the report.", _PROGRAM, background=True),
                    "The report is underway.",
                ),
            ):
                async with open_lane_host(root) as host:
                    context_id = await personal_context_id(host)
                    await post_directed_message(host, context_id, "Start the report")
                    state = await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context_id,
                        predicate=lambda state: bool(state.code_runs.running)
                        and any(
                            operation.request.name == WorkOperation.START.value
                            and operation.outcome is OperationOutcome.SUCCEEDED
                            for operation in state.operations.operations
                        ),
                        what="the running code to start its WorkItem",
                    )
                    (claim,) = state.code_runs.running
                    (item,) = state.work.items
                    assert item.phase is WorkPhase.ACTIVE
                    hold_host_at_cut(
                        connection,
                        _RunningWork(
                            context_id=ContextId(context_id),
                            work_item_id=item.work_item_id,
                            code_run_id=claim.code_run_id,
                        )
                        .model_dump_json()
                        .encode(),
                    )

    asyncio.run(run())


async def test_a_live_code_receipt_is_readable_after_its_host_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    work = _RunningWork.model_validate_json(
        await kill_host_at_cut(_stop_while_code_works, root, "work-started")
    )

    store = await SQLiteMessageLog.open(
        context_store_path(root, work.context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(work.context_id)),
    )
    try:
        current = assemble_current_context_state(await store.read_current_state())
        kept = await store.read_receipt_buckets(current.log_position)
        assert kept is not None
        period = ReceiptPeriodFacts.from_state(current, kept)
        assert period.work_code_run_bounds[work.work_item_id] == (
            str(work.code_run_id),
            str(work.code_run_id),
        )
        assert current.work.get(work.work_item_id).phase is WorkPhase.ACTIVE
    finally:
        await store.close()

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            receipt = await http.get(
                f"/ui-api/v1/contexts/{work.context_id}/receipts/{work.work_item_id}"
            )
            assert receipt.status_code == 200, receipt.text
            shown = receipt.json()["item"]
            assert shown["goal"] == _GOAL
            assert shown["outcome"] != "delivered"
            assert shown["summary"]["outcome_at"] is None
