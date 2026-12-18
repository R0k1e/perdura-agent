"""A CodeRun reads its Context as ``me`` and awaits Handles without owning them."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
async def test_an_inference_code_run_reads_its_context_as_me(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read who I am.",
                "page = await me.history(limit=5)\n"
                "capabilities = await me.capabilities()\n"
                "(\n"
                "    str(me.context.context_id),\n"
                "    me.dashboard.channel_id,\n"
                "    me.parent is None,\n"
                "    me.workspace.is_dir() and me.agentdir.is_dir() and me.userdir.is_dir(),\n"
                "    'items' in page,\n"
                "    capabilities['context_id'],\n"
                ")",
            ),
            "I know who I am.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Who are you?")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the inference CodeRun to read me",
            )
            (code_run,) = settled.code_runs.settled
            assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.traceback
            channel = operator_channel_id(ContextId(context))
            assert code_run.value_excerpt == repr(
                (
                    context,
                    str(channel),
                    True,
                    True,
                    True,
                    context,
                )
            )


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and awaits the download it starts.",
)
async def test_a_stopped_await_leaves_the_operation_running_for_the_next_await(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        url = origin.url("/gated?count=2&size=65536")
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Stop waiting once, then wait for the download again.",
                    "import asyncio\n"
                    "from pathlib import Path\n"
                    f"download = await web.download({url!r})\n"
                    "try:\n"
                    # The origin holds the body until the test sees this wait
                    # end, so this bound always expires first.
                    "    async with asyncio.timeout(0.2):\n"
                    "        await download\n"
                    "except TimeoutError:\n"
                    "    stopped = True\n"
                    "else:\n"
                    "    stopped = False\n"
                    "(stopped, Path(await download).stat().st_size)",
                    background=True,
                    notify="never",
                ),
                "The download is running.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Download the sample")
                server = host_server_state(host.app)

                def awaited_twice(state: ContextState) -> bool:
                    reads = [
                        record
                        for record in state.operations.operations
                        if record.request.name == "operation.result.read"
                    ]
                    return (
                        len(reads) == 2
                        and reads[0].phase is not OperationPhase.EXECUTING
                        and reads[1].phase is OperationPhase.EXECUTING
                    ) or bool(state.code_runs.settled)

                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=awaited_twice,
                    what="the CodeRun to stop one wait and start the next",
                )
                assert waiting.code_runs.running, waiting.code_runs.settled
                (download,) = (
                    record
                    for record in waiting.operations.operations
                    if record.request.name == "web.download"
                )
                assert download.phase is OperationPhase.EXECUTING
                origin.release.set()
                settled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.settled),
                    what="the second wait to return the downloaded file",
                )
                (code_run,) = settled.code_runs.settled
                assert code_run.outcome is CodeRunOutcome.SUCCEEDED, code_run.traceback
                assert code_run.value_excerpt == "(True, 131072)"
                assert any(
                    record.request.name == "web.download"
                    and record.outcome is OperationOutcome.SUCCEEDED
                    for record in settled.operations.operations
                )
