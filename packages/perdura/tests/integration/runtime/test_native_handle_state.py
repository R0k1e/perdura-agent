"""Native Handle state observes one real gated Operation without reading it."""

import json
import math
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.handle_work import PreparedHandleWork
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.effects.running import EffectRow
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId, OperationId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio
_TIMEOUT_SECONDS = 120
_PREPARATION_SECONDS = 2.0


def _record_state(name: str) -> str:
    return (
        "import json\n"
        f"(me.workspace / {name!r}).write_text(json.dumps(await download.state()))"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and observes its download handle.",
)
async def test_a_native_handle_observes_its_operation_without_reading_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = EffectRow.start

    async def start_after_a_wait(
        self: EffectRow, work: PreparedHandleWork | None
    ) -> None:
        if work is not None:
            await anyio.sleep(_PREPARATION_SECONDS)
        await start(self, work)

    monkeypatch.setattr(EffectRow, "start", start_after_a_wait)
    with StreamingOrigin() as origin:
        url = origin.url("/gated?count=2&size=65536")
        script = (
            code_tool_turn(
                "Start a download.",
                f"download = await web.download({url!r}, timeout={_TIMEOUT_SECONDS}).handle()\n"
                "(me.workspace / 'operation.txt').write_text(str(download.operation_id))",
            ),
            "Started.",
            code_tool_turn(
                "Observe the running download.", _record_state("running.json")
            ),
            "Observed.",
            "The download ended.",
            code_tool_turn(
                "Observe the result, then read it.",
                _record_state("unread.json") + "\nfrom pathlib import Path\n"
                "assert Path(await download).stat().st_size == 131072\n"
                + _record_state("read.json"),
            ),
            "Read.",
        )
        async with scripted_inference(tmp_path, monkeypatch, script) as inference:
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                owner = ContextId(context)
                server = host_server_state(host.app)
                runtime = server.services.runtime
                workspace = context_workspace_root(tmp_path, owner)
                try:
                    await converse(host, context, "Start the download")
                    assert await anyio.to_thread.run_sync(
                        origin.first_block_written.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    operation_id = OperationId(
                        (workspace / "operation.txt").read_text()
                    )
                    admitted = await view_context(runtime, owner)
                    operation = admitted.operation(operation_id)
                    assert operation.phase is OperationPhase.EXECUTING
                    assert operation.deadline_at is not None
                    # The limit counts from the start, after the held preparation.
                    assert (
                        operation.deadline_at - operation.requested_at
                        >= _TIMEOUT_SECONDS + _PREPARATION_SECONDS
                    )
                    await converse(host, context, "Observe the download")
                    during = await view_context(runtime, owner)
                    assert during.operation(operation_id).outcome is None
                    running = json.loads((workspace / "running.json").read_text())
                    assert running["reference"] == "present"
                    assert running["outcome"] is None
                    assert running["deadline_seconds"] == _TIMEOUT_SECONDS
                    assert running["read"] is False
                    assert isinstance(running["elapsed_seconds"], int)
                    assert running["elapsed_seconds"] >= 0
                finally:
                    origin.release.set()
                ended = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: (
                        state.operation(operation_id).outcome is not None
                        and len(state.inference_facts) > len(during.inference_facts)
                        and state.inference_facts[-1].phase in SETTLED_PHASES
                    ),
                    what="the turn that is told the gated download ended",
                )
                operation = ended.operation(operation_id)
                assert operation.outcome is OperationOutcome.SUCCEEDED
                elapsed = math.floor(
                    float(operation.terminal_clock - operation.requested_at)
                )
                await converse(host, context, "Observe and read the downloaded result")
                final = await view_context(runtime, owner)
                assert all(
                    item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in final.code_run_ends
                ), [(item.outcome, item.traceback) for item in final.code_run_ends]
                (result_read,) = (
                    item
                    for item in final.operations
                    if item.request.name == "operation.result.read"
                )
                assert result_read.outcome is OperationOutcome.SUCCEEDED
                assert isinstance(result_read.request.arguments, dict)
                assert result_read.request.arguments["operation_id"] == str(
                    operation_id
                )
                unread = json.loads((workspace / "unread.json").read_text())
                read = json.loads((workspace / "read.json").read_text())
                for observation in (unread, read):
                    assert observation["reference"] == "present"
                    assert observation["outcome"] == operation.outcome.value
                    assert observation["elapsed_seconds"] == elapsed
                    assert observation["deadline_seconds"] == _TIMEOUT_SECONDS
                assert running["elapsed_seconds"] <= elapsed
                assert unread["read"] is False
                assert read["read"] is True
                # Told while nothing had read it, and not again once code did.
                (told,) = (
                    shown
                    for payload in inference.received_payloads
                    if "call_settled" in (shown := str(payload))
                )
                assert str(operation_id) in told
