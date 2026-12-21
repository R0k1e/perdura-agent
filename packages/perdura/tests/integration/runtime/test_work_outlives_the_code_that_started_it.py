"""A download keeps its own outcome, and a wait never holds its CodeRun open.

Each test runs real code on a real Host. The local origin holds the body until
the test has seen how the code that asked for it ended.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.attached_im_chat import set_rules
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_SIZE = 131072
_STOPPED = "    async with asyncio.timeout(1):\n"
_NOTE_THE_PROCESS = (
    "import asyncio, os\nfrom pathlib import Path\nfirst_pid = os.getpid()\n"
)


@dataclass(frozen=True)
class _Conversation:
    """One Context whose requests each name the code that answers them."""

    host: LaneHost
    inference: QueuedInferenceServer
    context_id: str

    async def ask(self, marker: str, code: str) -> None:
        self.inference.answer_when(marker, execute_python_turn("Run it.", code))
        await post_directed_message(self.host, self.context_id, marker)

    async def settled(self, count: int) -> CodeRunSettlement:
        state = await self.wait(
            lambda current: len(current.code_runs.settled) >= count
            and not current.code_runs.pending
            and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
            f"CodeRun {count} and its request to end",
        )
        return state.code_runs.settled[count - 1]

    async def wait(self, predicate, what: str) -> ContextState:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.context_id,
            predicate=predicate,
            what=what,
        )


@asynccontextmanager
async def _model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[QueuedInferenceServer]:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        yield inference


@asynccontextmanager
async def _on_a_host(
    tmp_path: Path, inference: QueuedInferenceServer
) -> AsyncIterator[_Conversation]:
    async with open_lane_host(tmp_path) as host:
        yield _Conversation(host, inference, await personal_context_id(host))


@asynccontextmanager
async def _conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Conversation]:
    async with (
        _model(tmp_path, monkeypatch) as inference,
        _on_a_host(tmp_path, inference) as conversation,
    ):
        yield conversation


def _download(state: ContextState):
    """The download itself, not the call that started it and returned its Handle."""

    (operation,) = (
        item
        for item in state.operations.operations
        if item.request.name == "web.download"
        and item.host_handle_source_operation_id is not None
    )
    return operation


async def _cancel(conversation: _Conversation) -> None:
    state = await conversation.wait(lambda _: True, "the current control revision")
    cancelled = await conversation.host.sdk.contexts.cancel(
        SdkContextId(conversation.context_id),
        PublicContextControlRequest(expected_revision=state.record.control_revision),
        idempotency_key=IdempotencyKey("stop-this-code"),
    )
    assert isinstance(cancelled, Success), cancelled


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and starts one download.",
)
def _start(url: str, ending: str) -> str:
    return (
        f"{_NOTE_THE_PROCESS}"
        f"download = web.download({url!r})\n"
        "try:\n"
        # The origin holds the body until the code ended, so this bound always
        # expires first and leaves a download that runs.
        f"{_STOPPED}"
        "        await download\n"
        "except TimeoutError:\n"
        "    pass\n"
        f"{ending}"
    )


_READ = "import os\n(Path(await download).stat().st_size, os.getpid() == first_pid)"


async def test_a_download_runs_on_after_its_code_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        async with _conversation(tmp_path, monkeypatch) as conversation:
            await conversation.ask(
                "start-the-sheet",
                _start(
                    origin.url("/gated?count=2&size=65536"),
                    "raise ValueError('the sheet is not here yet')",
                ),
            )
            failed = await conversation.settled(1)
            assert failed.outcome is CodeRunOutcome.FAILED
            state = await conversation.wait(lambda _: True, "the recorded download")
            assert _download(state).phase is OperationPhase.EXECUTING
            origin.release.set()
            await conversation.ask("read-the-sheet", _READ)
            read = await conversation.settled(2)
            assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
            assert read.value_excerpt == f"({_SIZE}, True)"


async def test_a_download_runs_on_after_its_code_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        async with _conversation(tmp_path, monkeypatch) as conversation:
            await conversation.ask(
                "start-the-sheet",
                _start(
                    origin.url("/gated?count=2&size=65536"),
                    "await me.dashboard.send('Started')\nawait download",
                ),
            )
            await conversation.wait(
                lambda state: any(
                    getattr(message.content, "text", None) == "Started"
                    for message in state.communication.messages
                ),
                "the code to wait for its download again",
            )
            await _cancel(conversation)
            stopped = await conversation.settled(1)
            assert stopped.outcome is CodeRunOutcome.CANCELLED
            origin.release.set()
            finished = await conversation.wait(
                lambda state: _download(state).outcome is not None,
                "the download to reach its own outcome",
            )
            assert _download(finished).outcome is OperationOutcome.SUCCEEDED


async def test_a_cancel_remains_visible_after_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observing = anyio.Event()
    release = anyio.Event()
    armed = anyio.Event()
    read_authority = ContextRuntimeQueries.runtime_file_authority
    with StreamingOrigin() as origin:
        async with _conversation(tmp_path, monkeypatch) as conversation:

            async def hold_authority_read(
                queries: ContextRuntimeQueries, context_id: ContextId
            ) -> tuple[ContextState, CurrentFilePolicy]:
                if str(context_id) == conversation.context_id and armed.is_set():
                    observing.set()
                    await release.wait()
                return await read_authority(queries, context_id)

            monkeypatch.setattr(
                ContextRuntimeQueries, "runtime_file_authority", hold_authority_read
            )
            conversation.inference.answer_when(
                "start-waiting",
                code_tool_turn(
                    "Wait until cancelled.",
                    _start(
                        origin.url("/gated?count=2&size=65536"),
                        "await me.dashboard.send('Started')\nawait download",
                    ),
                    background=True,
                    notify="never",
                ),
            )
            await post_directed_message(
                conversation.host, conversation.context_id, "start-waiting"
            )
            running = await conversation.wait(
                lambda state: bool(state.code_runs.running)
                and any(
                    getattr(message.content, "text", None) == "Started"
                    for message in state.communication.messages
                )
                and any(
                    operation.request.name == "operation.result.read"
                    and operation.phase is OperationPhase.EXECUTING
                    for operation in state.operations.operations
                ),
                "the CodeRun to enter its second admitted download wait",
            )
            (claim,) = running.code_runs.running
            owner = SdkContextId(conversation.context_id)
            controls = conversation.host.sdk.contexts
            armed.set()
            try:
                paused = (
                    await controls.pause(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=running.record.control_revision
                        ),
                        idempotency_key=IdempotencyKey("pause-wait"),
                    )
                ).unwrap()
                # The observer has entered the authority read but has not taken
                # its snapshot. Both later controls must commit before it reads.
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await observing.wait()
                cancelled = (
                    await controls.cancel(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=paused.control_revision
                        ),
                        idempotency_key=IdempotencyKey("cancel-wait"),
                    )
                ).unwrap()
                resumed = (
                    await controls.resume(
                        owner,
                        PublicContextControlRequest(
                            expected_revision=cancelled.control_revision
                        ),
                        idempotency_key=IdempotencyKey("resume-wait"),
                    )
                ).unwrap()
                current = await conversation.wait(
                    lambda state: state.record.control_revision
                    == resumed.control_revision,
                    "the resumed Context before cancellation is observed",
                )
                assert current.record.control_action is ContextControlAction.RESUME
                assert current.code_runs.running == (claim,), current.code_runs.settled
            finally:
                release.set()

            stopped = await conversation.settled(1)
            assert stopped.claim == claim
            assert stopped.outcome is CodeRunOutcome.CANCELLED, stopped.traceback
            assert stopped.detail == "The operator cancelled this CodeRun"
            origin.release.set()
            await conversation.ask("compute-after-resume", "6 * 7")
            completed = await conversation.settled(2)
            assert completed.claim != claim
            assert completed.outcome is CodeRunOutcome.SUCCEEDED, completed.traceback
            assert completed.value_excerpt == "42"


async def test_a_download_runs_on_after_its_process_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = NetworkEndpointPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        host="unrelated.example",
        port=443,
    )
    with StreamingOrigin() as origin:
        async with _conversation(tmp_path, monkeypatch) as conversation:
            await conversation.ask(
                "start-the-sheet",
                _start(origin.url("/gated?count=2&size=65536"), "None"),
            )
            started = await conversation.settled(1)
            assert started.outcome is CodeRunOutcome.SUCCEEDED, started.traceback
            # Blocking an unrelated endpoint closes the idle process.
            await set_rules(
                conversation.host,
                conversation.context_id,
                {elsewhere: "none"},
                key="block-elsewhere",
            )
            await conversation.ask("look-again", "import os\nos.getpid() == first_pid")
            replaced = await conversation.settled(2)
            assert replaced.value_excerpt == "False", replaced.traceback
            origin.release.set()
            await conversation.ask("read-the-sheet", _READ)
            read = await conversation.settled(3)
            assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
            assert read.value_excerpt == f"({_SIZE}, False)"


async def test_a_download_the_host_stopped_has_an_unknown_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        async with _model(tmp_path, monkeypatch) as inference:
            async with _on_a_host(tmp_path, inference) as conversation:
                await conversation.ask(
                    "start-the-sheet",
                    _start(origin.url("/gated?count=2&size=65536"), "None"),
                )
                started = await conversation.settled(1)
                assert started.outcome is CodeRunOutcome.SUCCEEDED, started.traceback
            async with _on_a_host(tmp_path, inference) as reopened:
                await reopened.ask("read-the-sheet", "await download")
                read = await reopened.settled(2)
                assert read.outcome is CodeRunOutcome.FAILED
                stopped = await reopened.wait(lambda _: True, "the stopped download")
                assert _download(stopped).outcome is OperationOutcome.OUTCOME_UNKNOWN


_WAIT_FOR_WORK = (
    f"{_NOTE_THE_PROCESS}"
    "item = await work.create('Count the crates', done_when='Counted.')\n"
)


async def test_code_goes_on_after_it_stops_waiting_for_a_work_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        await conversation.ask(
            "wait-a-moment",
            f"{_WAIT_FOR_WORK}"
            "try:\n"
            f"{_STOPPED}"
            "        await item\n"
            "    ended = True\n"
            "except TimeoutError:\n"
            "    ended = False\n"
            "ended",
        )
        waited = await conversation.settled(1)
        assert waited.outcome is CodeRunOutcome.SUCCEEDED, waited.traceback
        assert waited.value_excerpt == "False"
        await conversation.ask(
            "finish-the-item",
            "await item.start()\nawait item.complete()\nawait item",
        )
        finished = await conversation.settled(2)
        assert finished.outcome is CodeRunOutcome.SUCCEEDED, finished.traceback


async def test_cancelling_code_that_waits_for_a_work_item_keeps_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _conversation(tmp_path, monkeypatch) as conversation:
        await conversation.ask("note-the-process", f"{_WAIT_FOR_WORK}None")
        noted = await conversation.settled(1)
        assert noted.outcome is CodeRunOutcome.SUCCEEDED, noted.traceback
        await conversation.ask("wait-for-it", "await item")
        await conversation.wait(
            lambda state: any(
                item.request.name == "work.await_completion"
                and item.phase is OperationPhase.EXECUTING
                for item in state.operations.operations
            ),
            "the code to wait for the WorkItem",
        )
        await _cancel(conversation)
        stopped = await conversation.settled(2)
        assert stopped.outcome is CodeRunOutcome.CANCELLED
        await conversation.ask("look-again", "import os\nos.getpid() == first_pid")
        same = await conversation.settled(3)
        assert same.value_excerpt == "True", same.traceback
