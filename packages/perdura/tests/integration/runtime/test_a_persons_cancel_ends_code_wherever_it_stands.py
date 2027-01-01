"""Code that a person cancels is recorded as cancelled, wherever it stood.

A call asked before the cancel is refused its start after it, and the code's
process is told of the cancel a moment later. Each test holds the code at one
place, cancels, and lets the refusal arrive first, as on a loaded machine.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.handle_work import EffectEntry
from perdura.abi.execution.sandbox_submission import SandboxSubmission
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    RecordedSyscallOutcome,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallRequest,
)
from perdura.infra.coderun.code_residency import ContextCodeEffects
from perdura.infra.runtime.effects.runner import ContextEffects
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunFileLimit,
    SandboxCodeRunResult,
)
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.kernel.context.code_run_state import (
    CODE_RUN_STILL_RUNNING,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
)
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.primitive.identities import OperationId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


class _HeldCall:
    """The first call of one name, held where a test asks for it."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.reached = anyio.Event()
        self.may_start = anyio.Event()

    async def hold(self, name: str) -> None:
        if name == self._name and not self.reached.is_set():
            self.reached.set()
            await self.may_start.wait()


def _tell_the_process_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the process hear of a cancel only once its code has ended."""

    run = SandboxProcess.run_code
    cancel = SandboxProcess.cancel_code
    code_ended = anyio.Event()

    async def run_and_tell(
        self: SandboxProcess,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        code_preparation: CodeRuntimePreparation,
        context: CodeRunContextBinding,
        file_limit: CodeRunFileLimit | None = None,
    ) -> SandboxCodeRunResult:
        try:
            return await run(
                self,
                submission=submission,
                canonical_code=canonical_code,
                code_preparation=code_preparation,
                context=context,
                file_limit=file_limit,
            )
        finally:
            code_ended.set()

    async def cancel_after_the_refusal(self: SandboxProcess, token: str) -> bool:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await code_ended.wait()
        return await cancel(self, token)

    monkeypatch.setattr(SandboxProcess, "run_code", run_and_tell)
    monkeypatch.setattr(SandboxProcess, "cancel_code", cancel_after_the_refusal)


def _hold(monkeypatch: pytest.MonkeyPatch, name: str) -> _HeldCall:
    """Hold a call after its request and before its start."""

    held = _HeldCall(name)
    _tell_the_process_last(monkeypatch)
    carry_out = ContextCodeEffects.__call__

    async def carry_out_later(
        self: ContextCodeEffects,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        await held.hold(str(request.name))
        return await carry_out(
            self, request, operation_id=operation_id, origin=origin, entry=entry
        )

    monkeypatch.setattr(ContextCodeEffects, "__call__", carry_out_later)
    return held


@asynccontextmanager
async def _running_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> AsyncIterator[tuple[LaneHost, str]]:
    with QueuedInferenceServer(["Noted."] * 4) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            inference.answer_when("run-the-sheet", execute_python_turn("Run it.", code))
            await post_directed_message(host, context, "run-the-sheet")
            yield host, context


async def _state(host: LaneHost, context: str, predicate, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app), context_id=context, predicate=predicate, what=what
    )


def _said(text: str) -> Callable[[ContextView], bool]:
    return lambda state: any(
        getattr(message.content, "text", None) == text for message in state.messages
    )


async def _cancel(host: LaneHost, context: str) -> None:
    state = await _state(host, context, lambda _: True, "the control revision")
    cancelled = await host.sdk.contexts.cancel(
        SdkContextId(context),
        PublicContextControlRequest(expected_revision=state.record.control_revision),
        idempotency_key=IdempotencyKey("stop-this-code"),
    )
    assert isinstance(cancelled, Success), cancelled


async def _settled(host: LaneHost, context: str) -> CodeRunSettlement:
    state = await _state(
        host,
        context,
        lambda current: current.code_run_ends
        and not current.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        "the code to end",
    )
    return state.code_run_ends[0]


@pytest.mark.parametrize(
    ("call", "code"),
    [
        ("communication.channel.send", "await me.dashboard.send('Here')"),
        ("web.download", "sheet = await web.download({url!r}).handle()"),
        ("operation.result.read", "await web.download({url!r})"),
    ],
    ids=["in-a-send", "asking-for-a-handle", "awaiting-a-result"],
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and starts one download.",
)
async def test_code_cancelled_in_a_call_is_recorded_as_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str, code: str
) -> None:
    held = _hold(monkeypatch, call)
    with StreamingOrigin() as origin:
        program = code.format(url=origin.url("/gated?count=2&size=65536"))
        async with _running_code(tmp_path, monkeypatch, program) as (host, context):
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.reached.wait()
                await _cancel(host, context)
            finally:
                held.may_start.set()
            stopped = await _settled(host, context)
            origin.release.set()
    assert stopped.outcome is CodeRunOutcome.CANCELLED, stopped.traceback
    assert stopped.detail == "The operator cancelled this CodeRun"


async def test_cancelled_code_sends_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Host takes the request after the cancel, before the process hears of it."""

    held = _HeldCall("communication.channel.send")
    _tell_the_process_last(monkeypatch)
    ask = ContextEffects.__call__

    async def ask_later(
        self: ContextEffects, request: SandboxSyscallRequest
    ) -> SandboxSyscallReply:
        await held.hold(str(request.name))
        return await ask(self, request)

    monkeypatch.setattr(ContextEffects, "__call__", ask_later)
    code = "await me.dashboard.send('Too late')"
    async with _running_code(tmp_path, monkeypatch, code) as (host, context):
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await held.reached.wait()
            await _cancel(host, context)
        finally:
            held.may_start.set()
        stopped = await _settled(host, context)
        ended = await _state(host, context, lambda _: True, "what the code sent")
    assert stopped.outcome is CodeRunOutcome.CANCELLED, stopped.traceback
    assert not _said("Too late")(ended)


async def test_stop_ends_code_that_never_yields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running_code(tmp_path, monkeypatch, "while True: pass") as (
        host,
        context,
    ):
        await _state(
            host,
            context,
            lambda state: any(
                frame.meta.name == CODE_RUN_STILL_RUNNING
                and CodeRunStillRunning.model_validate(frame.body).blocked_loop_seconds
                is not None
                for frame in state.inputs
            ),
            "the running code to block its event loop",
        )
        await _cancel(host, context)
        # product-budget: The default ten seconds of grace and five seconds for settlement.
        with anyio.fail_after(15):
            stopped = await _settled(host, context)
        assert stopped.outcome is CodeRunOutcome.CANCELLED, stopped.traceback


@pytest.mark.parametrize(
    "between",
    [
        "await asyncio.sleep(600)",
        "try:\n    await asyncio.sleep(600)\nfinally:\n    raise ValueError('not tidied')",
    ],
    ids=["asleep", "raising-as-it-ends"],
)
async def test_code_cancelled_between_two_calls_is_recorded_as_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: str
) -> None:
    code = f"import asyncio\nawait me.dashboard.send('Here')\n{between}"
    async with _running_code(tmp_path, monkeypatch, code) as (host, context):
        await _state(host, context, _said("Here"), "the code to have made its call")
        await _cancel(host, context)
        stopped = await _settled(host, context)
    assert stopped.outcome is CodeRunOutcome.CANCELLED, stopped.traceback
    assert stopped.detail == "The operator cancelled this CodeRun"
