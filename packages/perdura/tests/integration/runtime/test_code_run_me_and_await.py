"""A CodeRun reads its Context as ``me`` and awaits Handles without owning them."""

from pathlib import Path

import pytest
from helpers.computing_step import private_marker
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    WAIT_FOR_RESULT_SECONDS,
    code_tool_turn,
    scripted_inference,
)
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

# The bound on the wait expires when the test says so: once the Host recorded
# the wait's read, which a clock in the code cannot know.
_STOP_WAITING_NAME = "stop-waiting"
_WAIT_UNTIL_TOLD = f"""import asyncio
from pathlib import Path

async def stopped_waiting_for(handle):
    async def expire_when_told(bound):
        while not (Path(me.agentdir) / {_STOP_WAITING_NAME!r}).exists():
            await asyncio.sleep(0.01)
        bound.reschedule(asyncio.get_running_loop().time())

    try:
        async with asyncio.timeout(None) as bound:
            telling = asyncio.create_task(expire_when_told(bound))
            await handle
    except TimeoutError:
        await telling
        return True
    telling.cancel()
    return False

"""


def _result_reads(state: ContextState) -> list[OperationRecord]:
    return [
        record
        for record in state.operations.operations
        if record.request.name == "operation.result.read"
    ]


async def _expire_the_recorded_wait(
    host: HostServerState, instance_root: Path, context: str
) -> None:
    """End the code's bounded wait once the Host holds its read."""

    await wait_for_context_state(
        host,
        context_id=context,
        predicate=lambda state: bool(_result_reads(state)),
        what="the CodeRun's wait to reach the Host",
    )
    marker = private_marker(
        context_shared_root(instance_root, ContextId(context)), _STOP_WAITING_NAME
    )
    marker.write_text("stop", encoding="utf-8")


@pytest.mark.anyio
async def test_an_inference_code_run_reads_its_context_as_me(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read who I am.",
                "page = await me.history(limit=5)\n"
                "capabilities = await me.capabilities()\n"
                "(\n"
                "    me.context_id,\n"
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
    with StreamingOrigin() as origin:
        url = origin.url("/gated?count=2&size=65536")
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Stop waiting once, then wait for the download again.",
                    f"{_WAIT_UNTIL_TOLD}"
                    f"download = web.download({url!r})\n"
                    "stopped = await stopped_waiting_for(download)\n"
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
                    # A second read exists only once the bounded wait stopped
                    # and the code awaited the same Handle again.
                    return len(_result_reads(state)) == 2 or bool(
                        state.code_runs.settled
                    )

                await _expire_the_recorded_wait(server, tmp_path, context)
                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=awaited_twice,
                    what="the CodeRun to stop one wait and start the next",
                )
                assert waiting.code_runs.running, waiting.code_runs.settled
                assert any(
                    record.request.name == "web.download"
                    and record.phase is OperationPhase.EXECUTING
                    for record in waiting.operations.operations
                )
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


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and awaits the download it starts.",
)
async def test_a_cancelled_await_ends_its_code_run_and_a_later_code_run_reads_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        url = origin.url("/gated?count=2&size=65536")
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Start the download and stop waiting for it.",
                    f"{_WAIT_UNTIL_TOLD}"
                    f"download = web.download({url!r})\n"
                    "stopped = await stopped_waiting_for(download)\n"
                    "stopped",
                    wait=WAIT_FOR_RESULT_SECONDS,
                ),
                code_tool_turn(
                    "Read the finished download.",
                    "from pathlib import Path\nPath(await download).stat().st_size",
                ),
                "The download finished.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Download the sample")
                server = host_server_state(host.app)
                await _expire_the_recorded_wait(server, tmp_path, context)
                # The origin holds the body until this point, so the first
                # CodeRun can only settle by ending its read, not the download.
                stopped = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.settled),
                    what="the CodeRun that stopped waiting to settle",
                )
                (first,) = stopped.code_runs.settled
                assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
                assert first.value_excerpt == "True"
                assert any(
                    record.request.name == "web.download"
                    and record.phase is OperationPhase.EXECUTING
                    for record in stopped.operations.operations
                )
                (read,) = _result_reads(stopped)
                assert read.outcome is OperationOutcome.CANCELLED
                origin.release.set()
                settled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: len(state.code_runs.settled) == 2,
                    what="the later CodeRun to read the downloaded file",
                )
                second = settled.code_runs.settled[-1]
                assert second.outcome is CodeRunOutcome.SUCCEEDED, second.traceback
                assert second.value_excerpt == "131072"
