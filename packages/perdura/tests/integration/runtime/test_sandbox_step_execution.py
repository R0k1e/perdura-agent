"""Recovered behavior: Step execution semantics inside the sandbox runtime.

Each test submits real Agent code to the real ``exec_step_flow`` entry point
against a real ``TaskExecutionNamespace``, and observes only what crosses the
sandbox process boundary: emitted output messages, the ``exec_result`` message,
the resulting namespace, and workdir artifacts. The host side of the IPC
channel is the sole stand-in — it is the true external edge.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import signal
import time
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.canonical_code import (
    ReturnConstruct,
    ReturnConstructKind,
    ReturnNotTaken,
    ReturnNotTakenReason,
)
from perdura.abi.execution.current_context import get_sandbox_ctx, set_sandbox_ctx
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.return_contract_excerpt import return_contract_excerpt
from perdura.abi.execution.sandbox import ISandboxCtx, SandboxProfile
from perdura.abi.execution.sandbox_submission import SandboxSubmissionKind
from perdura.abi.execution.syscall import (
    OperationFailed,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.execution.value_preview import (
    python_value_text,
)
from perdura.abi.execution.verification import (
    VerifyPassReceipt,
    verify_pass_receipt,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.sandbox_bindings import ToolClassSpec
from perdura.abi.tool.async_result import PendingHandleReference
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxFailedOutcome
from perdura.infra.runtime.sandbox import bootstrap_commands, deadline_stop
from perdura.infra.runtime.sandbox.blob_store import (
    SharedBlobStore,
    create_shared_blob_journal,
    decode_uid,
    open_shared_memory,
    read_shm,
)
from perdura.infra.runtime.sandbox.bootstrap import (
    TaskExecutionNamespace,
    bind_top_level_tool,
    build_system_namespace,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import Module
from perdura.infra.runtime.sandbox.bootstrap_commands import dispatch_command
from perdura.infra.runtime.sandbox.exec_flow import ToolMaps, exec_step_flow
from perdura.infra.runtime.sandbox.exec_output import PrintWriter
from perdura.infra.runtime.sandbox.patches import resolve_compute_ceilings
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_ipc import deserialize_result
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus, sys_call
from perdura.infra.runtime.sandbox.unawaited_calls import (
    UNAWAITED_CALL_SUMMARY,
    UnawaitedCall,
    unawaited_calls_sentence,
)
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.work.models import WorkPhase
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.namespace_generation import dump_namespace, load_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_tool_defs import WorkCreateTool
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

_CONTEXT_ID = ContextId("context-step-execution")
_RUN_ID = RunId("run-step-execution")
_RUNTIME_IDENTITY = derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1)

type StepMessage = dict[str, Any]

# The blob stores this test's sandbox contexts allocate from, retired when the
# test ends.
_prepared_blob_stores: list[SharedBlobStore] = []


@pytest.fixture(autouse=True)
def _retire_prepared_blob_stores() -> Iterator[None]:
    yield
    while _prepared_blob_stores:
        _prepared_blob_stores.pop().retire()


class _HostChannel:
    """Host end of the sandbox event channel; answers kernel-owned syscalls."""

    def __init__(self) -> None:
        self.messages: list[StepMessage] = []
        self.context: SandboxProcessContext | None = None

    def bind(self, context: SandboxProcessContext) -> None:
        self.context = context

    def send_multipart(self, parts: list[bytes]) -> None:
        message = json.loads(parts[1].decode("utf-8"))
        self.messages.append(message)
        if message.get("type") != "syscall_request":
            return
        context = self.context
        if context is None:
            raise RuntimeError("_HostChannel.send_multipart: context is not bound")
        pending = context.pending_syscalls.get(str(message["operation_id"]))
        if pending is None or pending.done():
            return
        pending.set_result(
            {
                "operation_id": message["operation_id"],
                "outcome": {
                    "kind": "succeeded",
                    "result": {
                        "value": self._kernel_value(message),
                    },
                },
            }
        )

    def _kernel_value(self, message: StepMessage) -> object:
        name = message.get("name")
        if name == "entropy.bytes":
            requested = int(message["arguments"]["n"])
            return {"data_b64": base64.b64encode(bytes(requested)).decode("ascii")}
        return None

    def exec_result(self) -> StepMessage:
        results = [
            message for message in self.messages if message.get("type") == "exec_result"
        ]
        if len(results) != 1:
            raise AssertionError(
                f"expected exactly one exec_result, got {len(results)}"
            )
        return results[0]


class _Increment(Tool):
    contract = tool_contract(
        name="increment",
        description="Increment a value.",
        signature="await probe.increment(value: int) -> int",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, value: int) -> int:
        return value + 1

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _Refuses(Tool):
    contract = tool_contract(
        name="refuse",
        description="Refuse with a typed operation failure.",
        signature="await probe.refuse() -> int",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> int:
        raise OperationFailed(
            expected_syscall_error(
                "The probe refused.",
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("probe_refused"),
                summary="probe refused",
                details={},
            )
        )

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _LeftProbe(Tool):
    contract = tool_contract(
        name="left",
        description="Run the left concurrent probe.",
        signature="await probe.left() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __init__(self, right_started: anyio.Event, left_second: anyio.Event) -> None:
        self._right_started = right_started
        self._left_second = left_second

    async def __call__(self) -> str:
        await get_sandbox_ctx().sys_call("probe.left.first", {})
        await self._right_started.wait()
        await get_sandbox_ctx().sys_call("probe.left.second", {})
        self._left_second.set()
        return "left"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _RightProbe(Tool):
    contract = tool_contract(
        name="right",
        description="Run the right concurrent probe.",
        signature="await probe.right() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def __init__(self, right_started: anyio.Event, left_second: anyio.Event) -> None:
        self._right_started = right_started
        self._left_second = left_second

    async def __call__(self) -> str:
        self._right_started.set()
        await self._left_second.wait()
        await get_sandbox_ctx().sys_call("probe.right", {})
        return "right"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _NestedInnerProbe(Tool):
    contract = tool_contract(
        name="inner",
        description="Run the nested inner probe.",
        signature="await probe.inner() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await get_sandbox_ctx().sys_call("probe.inner", {})
        return "inner"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _NestedOuterProbe(Tool):
    contract = tool_contract(
        name="outer",
        description="Run the nested outer probe.",
        signature="await probe.outer() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        namespace = get_sandbox_ctx().namespace_ref
        if namespace is None:
            raise RuntimeError("nested probe requires a live namespace")
        inner = namespace["probe"]
        if not isinstance(inner, Module):
            raise TypeError("nested probe namespace binding is not a Module")
        inner_call = inner.inner
        if not callable(inner_call):
            raise TypeError("nested probe inner binding is not callable")
        # `callable()` narrows to every possible callable, which has no safe
        # argument list, so the call site needs the shape this binding actually
        # has. The isawaitable check below is what verifies it at runtime.
        result = cast("Callable[[], object]", inner_call)()
        if not inspect.isawaitable(result):
            raise TypeError("nested probe inner binding is not awaitable")
        # Same dynamic-namespace-lookup shape as the cast above: `isawaitable`
        # is a runtime check, not a type guard, so the checker cannot narrow
        # `result` on its own.
        return await cast("Awaitable[str]", result)

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _FailingProbe(Tool):
    contract = tool_contract(
        name="fail",
        description="Fail the cancellation probe.",
        signature="await probe.fail() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await anyio.sleep(0)
        raise RuntimeError("probe failure")

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _CancelledProbe(Tool):
    contract = tool_contract(
        name="cancelled",
        description="Wait until the fail-fast gather cancels this call.",
        signature="await probe.cancelled() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await anyio.sleep(60)
        return "unreachable"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _RecoveryProbe(Tool):
    contract = tool_contract(
        name="recovery",
        description="Run after a cancelled sibling has unwound.",
        signature="await probe.recovery() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await get_sandbox_ctx().sys_call("probe.recovery", {})
        return "recovered"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _ScopedLeft(Tool):
    contract = tool_contract(
        name="left",
        description="Run the left scoped probe.",
        signature="await probe.left() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await anyio.sleep(0)
        await get_sandbox_ctx().sys_call("probe.scoped.left", {})
        return "left"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _ScopedRight(Tool):
    contract = tool_contract(
        name="right",
        description="Run the right scoped probe.",
        signature="await probe.right() -> str",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> str:
        await anyio.sleep(0)
        await get_sandbox_ctx().sys_call("probe.scoped.right", {})
        return "right"

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


def _sandbox_context(workdir: Path, channel: _HostChannel) -> SandboxProcessContext:
    workdir.mkdir(parents=True, exist_ok=True)
    # Like a started sandbox, the context allocates blobs from one journaled
    # store whose private Linux shm directory is acquired first.
    blob_store = SharedBlobStore(
        journal_directory=create_shared_blob_journal(
            workdir.parent / f"{workdir.name}-shared-blob-owners"
        )
    )
    blob_store.prepare()
    _prepared_blob_stores.append(blob_store)
    security_config = SecurityConfig()
    patch = build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security_config.rlimit_as_mb,
            rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
        ),
        process_boundary_guarantees=(),
        shared_blob_journal_directory=blob_store.journal_directory,
    )
    context = SandboxProcessContext(
        patch=patch,
        blob_namespace=blob_store.namespace,
        workdir=str(workdir),
        runtime_artifacts_root=str(workdir / "runtime"),
        media_inputs_root=str(workdir / "runtime" / "media-inputs"),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=_RUNTIME_IDENTITY,
        pub_socket=channel,
    )
    channel.bind(context)
    return context


def _sandbox_runtime(
    workdir: Path,
) -> tuple[SandboxProcessContext, _HostChannel, TaskExecutionNamespace]:
    channel = _HostChannel()
    context = _sandbox_context(workdir, channel)
    # Mirrors bootstrap ordering: the process-wide sandbox context is installed
    # before the system namespace is built.
    set_sandbox_ctx(SandboxCtxBus(context))
    namespace = TaskExecutionNamespace(
        context,
        kernel_ns=build_system_namespace(context, [], {}),
    )
    context.namespace_ref = namespace
    return context, channel, namespace


def _step_spool_path(context: SandboxProcessContext, step_id: str) -> Path:
    return (
        Path(context.runtime_artifacts_root)
        / "step-output"
        / f"{hashlib.sha256(step_id.encode('utf-8')).hexdigest()}.txt"
    )


async def _submit(
    context: SandboxProcessContext,
    namespace: TaskExecutionNamespace,
    tool_maps: ToolMaps,
    *,
    code: str,
    step_id: str,
    seq: int = 1,
    submission_kind: SandboxSubmissionKind = SandboxSubmissionKind.AGENT_STEP,
) -> None:
    await exec_step_flow(
        {
            "seq": seq,
            "submission_token": step_id,
            "submission_kind": submission_kind.value,
            "first_operation_ordinal": FIRST_SANDBOX_OPERATION_ORDINAL,
            "code": code,
            "line_offset": 1,
            "deadline_at": time.time() + 30.0,
            "kill_at": time.time() + 35.0,
            "text_output_spool": _step_spool_path(context, step_id)
            .relative_to(Path(context.runtime_artifacts_root))
            .as_posix(),
        },
        namespace,
        context,
        tool_maps,
    )


@pytest.mark.parametrize("prepared", [True, False])
async def test_only_prepared_managed_code_imports_native_asyncio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepared: bool
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "code")
    context.patch["execution_mode"] = "agent_step"
    request: dict[str, object] = {"type": "prepare_code_runtime", "_seq": 1}
    if prepared:
        payload = dump_namespace(
            {"preparation": CodeRuntimePreparation(args=encoded_python_value({}))}
        )
        monkeypatch.setattr(bootstrap_commands, "read_shm", lambda *_a, **_kw: payload)
        request["preparation_shm_uid"] = "code-preparation"
    dispatch_command(
        request, context, namespace, ToolMaps(), asyncio.get_running_loop()
    )
    expected_preparation = "ok" if prepared else "error"
    assert (
        channel.messages[-1]["type"] == f"prepare_code_runtime_{expected_preparation}"
    ), channel.messages[-1]

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "import asyncio\n"
            "values = await asyncio.gather(\n"
            "    asyncio.sleep(0, result=1), asyncio.sleep(0, result=2)\n"
            ")\n"
            "drained = False\n"
            "async def background():\n"
            "    global drained\n"
            "    try:\n"
            "        await asyncio.Event().wait()\n"
            "    finally:\n"
            "        drained = True\n"
            "asyncio.create_task(background())\n"
            "await asyncio.sleep(0)\n"
        ),
        step_id="asyncio-import",
        submission_kind=(
            SandboxSubmissionKind.CODE_RESOURCE
            if prepared
            else SandboxSubmissionKind.AGENT_STEP
        ),
    )

    result = channel.exec_result()
    if prepared:
        assert result["exit"] == "normal"
        assert namespace["values"] == [1, 2]
        assert namespace["drained"] is True
        channel.messages.clear()
        await _submit(
            context,
            namespace,
            ToolMaps(),
            code="values.append(await asyncio.sleep(0, result=sum(values)))",
            step_id="asyncio-reuse",
            seq=2,
            submission_kind=SandboxSubmissionKind.CODE_RESOURCE,
        )
        assert channel.exec_result()["exit"] == "normal"
        assert namespace["values"] == [1, 2, 3]
    else:
        assert result["exit"] == "failure"
        assert "asyncio" in str(result["reason"])
        assert "values" not in namespace


@pytest.mark.anyio
@pytest.mark.parametrize("scope_elapsed", [0.0, 7.0])
@pytest.mark.parametrize(
    "code", ["kept = 1", "raise RuntimeError('step failed')", "await wait_forever()"]
)
async def test_a_step_restores_the_outer_interval_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, scope_elapsed: float
) -> None:
    context, _channel, namespace = _sandbox_runtime(tmp_path / "timer-step")
    clock = iter((100.0, 100.0 + scope_elapsed))
    monkeypatch.setattr(
        deadline_stop, "time", SimpleNamespace(time=time.time, monotonic=clock.__next__)
    )
    entered = asyncio.Event()

    async def wait_forever() -> None:
        entered.set()
        await asyncio.Event().wait()

    namespace["wait_forever"] = wait_forever
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 0)

    def outer_alarm(signum: int, frame: object) -> None:
        del signum, frame
        raise AssertionError("the outer timer must remain beyond this short Step")

    try:
        signal.signal(signal.SIGALRM, outer_alarm)
        signal.setitimer(signal.ITIMER_REAL, 120.0, 60.0)
        real_setitimer = signal.setitimer
        restored_timers = []

        def record_timer(
            which: int, seconds: float, interval: float = 0
        ) -> tuple[float, float]:
            previous = real_setitimer(which, seconds, interval)
            if interval == 60.0:
                restored_timers.append((seconds, interval))
            if previous[1] == 60.0:
                return 120.0, 60.0
            return previous

        monkeypatch.setattr(signal, "setitimer", record_timer)
        if code == "await wait_forever()":
            step = asyncio.create_task(
                _submit(context, namespace, ToolMaps(), code=code, step_id="timer-step")
            )
            await entered.wait()
            step.cancel()
            await asyncio.gather(step, return_exceptions=True)
            assert step.cancelled()
        else:
            await _submit(
                context, namespace, ToolMaps(), code=code, step_id="timer-step"
            )
        _, interval = signal.getitimer(signal.ITIMER_REAL)
        assert restored_timers == [(120.0 - scope_elapsed, 60.0)]
        assert interval == 60.0
        assert signal.getsignal(signal.SIGALRM) is outer_alarm
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def _return_not_taken(exec_result: StepMessage) -> ReturnNotTaken:
    """Why the sandbox says a return was not taken, as it crossed the boundary."""

    return ReturnNotTaken.model_validate(exec_result["return_not_taken"])


def _name_from_this_step(name: str) -> ReturnNotTaken:
    return ReturnNotTaken(
        reason=ReturnNotTakenReason.NAME_FROM_THIS_STEP,
        constructs=(ReturnConstruct(kind=ReturnConstructKind.NAME, name=name),),
    )


_UNREAD_OUTPUT = ReturnNotTaken(reason=ReturnNotTakenReason.UNREAD_OUTPUT)


def _read_finish_payload(exec_result: StepMessage) -> object:
    uid = str(exec_result["payload_shm_uid"])
    try:
        return read_shm(uid, namespace=decode_uid(uid)[0].rsplit("_", 1)[0])
    finally:
        name, _, _ = decode_uid(uid)
        shared = open_shared_memory(name=name, namespace=name.rsplit("_", 1)[0])
        shared.close()
        shared.unlink()


def test_step_scoped_keys_are_stable_within_one_step(tmp_path: Path) -> None:
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=_RUNTIME_IDENTITY,
    )

    context.begin_step_identity(
        step_id=StepId("step-stable"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    first_operation = context.next_operation_id()
    first_invocation = context.next_invocation_key()

    context.begin_step_identity(
        step_id=StepId("step-stable"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    repeated_operation = context.next_operation_id()
    repeated_invocation = context.next_invocation_key()

    assert repeated_operation == first_operation
    assert repeated_invocation == first_invocation


def test_step_scoped_keys_differ_for_a_new_step(tmp_path: Path) -> None:
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=_RUNTIME_IDENTITY,
    )

    context.begin_step_identity(
        step_id=StepId("step-one"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    baseline_operation = context.next_operation_id()
    baseline_invocation = context.next_invocation_key()

    context.begin_step_identity(
        step_id=StepId("step-two"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )

    assert context.next_operation_id() != baseline_operation
    assert context.next_invocation_key() != baseline_invocation


async def test_tool_calls_are_recorded_by_qualified_public_name(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["increment"],
            short_name="probe",
            tool_descriptions={"increment": "Increment"},
            tool_signatures={"increment": "await probe.increment(value: int) -> int"},
            tool_instances={"increment": _Increment()},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="outcome = await probe.increment(1)\n",
        step_id="step-tool-call",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == [
        "probe.increment"
    ]
    assert exec_result["tool_calls"][0]["result"] == 2
    assert namespace["outcome"] == 2


def _bind_verify(
    context: SandboxProcessContext, namespace: TaskExecutionNamespace
) -> None:
    """Bind the root ``verify`` primitive the way top-level tools are bound."""

    namespace.update_kernel(
        "verify", bind_top_level_tool(_primitive_tool_spec("verify"), context)
    )


def _primitive_tool_spec(name: str) -> ToolClassSpec:
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if package.manifest.name == "primitives"
    )
    document = package.declarations
    digest = package.content_digest
    if document is None or digest is None:
        raise ValueError("The sandbox primitive requires its admitted package")
    identity = PluginModulePackage(
        name=package.manifest.name,
        content_digest=digest,
        root=package.root,
        lease_lock=package.lease_lock,
    )
    tool = next(
        tool
        for surface in document.tools
        for tool in surface.tools
        if tool.contract.name == name
    )
    return tool.model_copy(
        update={
            "package": identity,
            "check_failed": tool.check_failed.model_copy(update={"package": identity})
            if tool.check_failed is not None
            else None,
        }
    )


async def test_verify_call_is_recorded_in_the_steps_tool_call_audit_trail(
    tmp_path: Path,
) -> None:
    """A passing ``await verify(...)`` is one audit row whose result is the
    bounded receipt, while the Agent's Python value stays the report.
    """
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    _bind_verify(context, namespace)

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "report = await verify(\n"
            "    'items', lambda: ['a', 'b'],\n"
            "    {'args': [], 'expected': ['a', 'b']},\n"
            ")\n"
        ),
        step_id="step-verify-audit",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == ["verify"]
    recorded_call = exec_result["tool_calls"][0]
    assert recorded_call["error"] is None
    assert recorded_call["args"]["args"][0] == "items"
    assert namespace["report"].passed is True
    assert VerifyPassReceipt.model_validate(recorded_call["result"]) == (
        verify_pass_receipt(namespace["report"])
    )


async def test_a_failing_verify_call_keeps_the_difference_on_the_report(
    tmp_path: Path,
) -> None:
    """A mismatch is recorded, raises ``verify.CheckFailed``, and leaves the
    difference on the report rather than in the exception sentence.
    """
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    _bind_verify(context, namespace)

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "failure_difference = ''\n"
            "failure_sentence = ''\n"
            "try:\n"
            "    await verify(\n"
            "        'items', lambda: ['a', ''],\n"
            "        {'args': [], 'expected': ['a', 'b']},\n"
            "    )\n"
            "except verify.CheckFailed as error:\n"
            "    failure_difference = error.report.difference\n"
            "    failure_sentence = str(error)\n"
        ),
        step_id="step-verify-failure-audit",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == ["verify"]
    assert exec_result["tool_calls"][0]["error"] is not None
    assert "index 1" in namespace["failure_difference"]


async def run_concurrently(*calls: Awaitable[object]) -> list[object]:
    """A provider-side probe of overlapping calls, independent of Agent APIs."""
    results: list[object] = [None] * len(calls)
    first_error: BaseException | None = None

    async def run(index: int, call: Awaitable[object]) -> None:
        nonlocal first_error
        try:
            results[index] = await call
        except BaseException as error:
            if first_error is None:
                first_error = error
            group.cancel_scope.cancel()

    async with anyio.create_task_group() as group:
        for index, call in enumerate(calls):
            group.start_soon(run, index, call)
    if first_error is not None:
        raise first_error
    return results


async def test_concurrent_tool_calls_keep_syscall_and_parent_attribution(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("run_concurrently", run_concurrently)
    right_started = anyio.Event()
    left_second = anyio.Event()
    left = _LeftProbe(right_started, left_second)
    right = _RightProbe(right_started, left_second)
    left.setup(SandboxCtxBus(context))
    right.setup(SandboxCtxBus(context))
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["left", "right"],
            short_name="probe",
            tool_descriptions={"left": "Left", "right": "Right"},
            tool_signatures={
                "left": "await probe.left() -> str",
                "right": "await probe.right() -> str",
            },
            tool_instances={"left": left, "right": right},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "left_result, right_result = await run_concurrently(\n"
            "    probe.left(), probe.right(),\n"
            ")\n"
        ),
        step_id="step-concurrent-attribution",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    requests = [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request"
        and str(message.get("name", "")).startswith("probe.")
    ]
    assert [message["name"] for message in requests] == [
        "probe.left.first",
        "probe.left.second",
        "probe.right",
    ]
    assert [message["tool_name"] for message in requests] == [
        "probe.left",
        "probe.left",
        "probe.right",
    ]
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == [
        "probe.left",
        "probe.right",
    ]
    assert [call["parent_invocation_key"] for call in exec_result["tool_calls"]] == [
        None,
        None,
    ]


async def test_nested_tool_call_retains_its_true_parent(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    inner = _NestedInnerProbe()
    outer = _NestedOuterProbe()
    inner.setup(SandboxCtxBus(context))
    outer.setup(SandboxCtxBus(context))
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["inner", "outer"],
            short_name="probe",
            tool_descriptions={"inner": "Inner", "outer": "Outer"},
            tool_signatures={
                "inner": "await probe.inner() -> str",
                "outer": "await probe.outer() -> str",
            },
            tool_instances={"inner": inner, "outer": outer},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="result = await probe.outer()\n",
        step_id="step-nested-attribution",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    calls = exec_result["tool_calls"]
    assert [call["tool_name"] for call in calls] == [
        "probe.inner",
        "probe.outer",
    ]
    assert calls[0]["parent_invocation_key"] is not None
    assert calls[0]["parent_invocation_key"] == calls[1]["invocation_key"]
    requests = [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request"
        and str(message.get("name", "")).startswith("probe.")
    ]
    assert [message["tool_name"] for message in requests] == ["probe.inner"]


async def test_cancelled_and_failed_tools_leave_no_stale_attribution(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("run_concurrently", run_concurrently)
    failing = _FailingProbe()
    cancelled = _CancelledProbe()
    recovery = _RecoveryProbe()
    for tool in (failing, cancelled, recovery):
        tool.setup(SandboxCtxBus(context))
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["fail", "cancelled", "recovery"],
            short_name="probe",
            tool_descriptions={
                "fail": "Fail",
                "cancelled": "Cancelled",
                "recovery": "Recovery",
            },
            tool_signatures={
                "fail": "await probe.fail() -> str",
                "cancelled": "await probe.cancelled() -> str",
                "recovery": "await probe.recovery() -> str",
            },
            tool_instances={
                "fail": failing,
                "cancelled": cancelled,
                "recovery": recovery,
            },
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "try:\n"
            "    await run_concurrently(\n"
            "        probe.cancelled(), probe.fail()\n"
            "    )\n"
            "except RuntimeError:\n"
            "    pass\n"
            "recovered = await probe.recovery()\n"
        ),
        step_id="step-attribution-unwind",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    calls = exec_result["tool_calls"]
    assert [call["tool_name"] for call in calls] == [
        "probe.fail",
        "probe.recovery",
    ]
    assert calls[0]["error"] is not None
    assert calls[1]["error"] is None
    assert calls[1]["parent_invocation_key"] is None
    requests = [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request"
        and str(message.get("name", "")).startswith("probe.")
    ]
    assert [message["tool_name"] for message in requests] == ["probe.recovery"]


async def test_a_tool_call_records_the_statement_line_that_issued_it(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["increment"],
            short_name="probe",
            tool_descriptions={"increment": "Increment"},
            tool_signatures={"increment": "await probe.increment(value: int) -> int"},
            tool_instances={"increment": _Increment()},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "seed = 1\n"
            "first = await probe.increment(seed)\n"
            "second = await probe.increment(first)\n"
        ),
        step_id="step-tool-line",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["source_line"] for call in exec_result["tool_calls"]] == [2, 3]


async def test_a_tool_call_nested_in_a_block_records_its_own_line(
    tmp_path: Path,
) -> None:
    """A call inside `with`/`for`/`if` belongs to the call's line, not the block's."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["increment"],
            short_name="probe",
            tool_descriptions={"increment": "Increment"},
            tool_signatures={"increment": "await probe.increment(value: int) -> int"},
            tool_instances={"increment": _Increment()},
        ),
    )
    namespace["work"] = WorkItemHandle(
        work_item_id="work-nested",
        context_id=_CONTEXT_ID,
        goal="nested",
        phase=WorkPhase.ACTIVE.value,
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "seed = 1\n"  # 1
            "if True:\n"  # 2
            "    scoped = await probe.increment(seed)\n"  # 3
            "for _ in range(1):\n"  # 4
            "    if scoped:\n"  # 5
            "        looped = await probe.increment(scoped)\n"  # 6
        ),
        step_id="step-nested-tool-line",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["source_line"] for call in exec_result["tool_calls"]] == [3, 6]


async def test_a_tool_call_inside_a_helper_keeps_the_calling_statement_line(
    tmp_path: Path,
) -> None:
    """Descent stops at a function body: the caller's statement owns the call."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["increment"],
            short_name="probe",
            tool_descriptions={"increment": "Increment"},
            tool_signatures={"increment": "await probe.increment(value: int) -> int"},
            tool_instances={"increment": _Increment()},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "async def bump(value):\n"  # 1
            '    """Bump a value through the probe."""\n'  # 2
            "    return await probe.increment(value)\n"  # 3
            "result = await bump(1)\n"  # 4
        ),
        step_id="step-helper-tool-line",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert [call["source_line"] for call in exec_result["tool_calls"]] == [4]


async def test_an_agent_defined_function_keeps_its_docstring_in_the_observation(
    tmp_path: Path,
) -> None:
    """A line marker ahead of a docstring would empty `documentation_summary`."""

    context, _channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            'def bump(value):\n    """Bump a value by one."""\n    return value + 1\n'
        ),
        step_id="step-documented",
    )

    observation = namespace.observe_data_plane(
        step_id=StepId("step-documented"),
        value_limit=400,
        hard_limit_bytes=20_000_000,
        top_n=5,
    )
    documented = next(
        function for function in observation.functions if function.public_path == "bump"
    )
    assert documented.documentation_summary == "Bump a value by one."


async def test_an_agent_variable_shadows_a_runtime_name_until_it_is_deleted(
    tmp_path: Path,
) -> None:
    """`comms = {...}` is an ordinary variable; `del comms` brings `comms` back."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    runtime_comms = _probe_module(context)
    namespace.update_kernel("comms", runtime_comms)

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="comms = {'pixels': 4}\n",
        step_id="step-shadow-assign",
    )
    assigned = channel.exec_result()
    assert assigned["exit"] != "failure", assigned.get("reason")
    assert namespace["comms"] == {"pixels": 4}

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="pixels = comms['pixels']\n",
        step_id="step-shadow-read",
        seq=2,
    )
    read = channel.exec_result()
    assert read["exit"] != "failure", read.get("reason")
    assert namespace["pixels"] == 4

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="del comms\n",
        step_id="step-shadow-delete",
        seq=3,
    )
    deleted = channel.exec_result()
    assert deleted["exit"] != "failure", deleted.get("reason")
    assert namespace["comms"] is runtime_comms
    assert "comms" in namespace.public_name_set()


async def test_a_step_that_newly_shadows_a_runtime_name_is_told_once(
    tmp_path: Path,
) -> None:
    """The observation names each runtime name this Step left shadowed.

    A later Step that merely uses the shadow gets no new notice; deleting the
    shadow and shadowing again is a new shadowing and is told again.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("comms", _probe_module(context))

    async def run(code: str, seq: int) -> str:
        channel.messages.clear()
        await _submit(
            context,
            namespace,
            ToolMaps(),
            code=code,
            step_id=f"step-shadow-notice-{seq}",
            seq=seq,
        )
        result = channel.exec_result()
        assert result["exit"] != "failure", result.get("reason")
        return str(result["text_output"])

    shadow_notice = "`comms`"
    assert shadow_notice in await run("comms = 1\n", 1)
    already_told = await run("total = comms + 1\nprint(total)\n", 2)
    assert shadow_notice not in already_told, already_told
    await run("del comms\n", 3)
    assert shadow_notice in await run("comms = 2\n", 4)


@pytest.mark.parametrize(
    "assignment",
    [
        "time = []\n",
        "def HandleNotReady():\n    return None\n",
        "me = 1\n",
    ],
)
async def test_every_runtime_name_accepts_an_agent_assignment(
    tmp_path: Path,
    assignment: str,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=assignment,
        step_id="step-assign-runtime-name",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] != "failure", exec_result.get("reason")


async def test_importing_a_runtime_module_restores_a_shadowed_name(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    runtime_events = _probe_module(context)
    namespace.update_kernel("events", runtime_events)

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="events = []\nimport events\n",
        step_id="step-import-restores",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] != "failure", exec_result.get("reason")
    assert namespace["events"] is runtime_events
    assert namespace.durable_items() == {}


async def test_a_namespace_generation_holds_the_shadow_and_never_the_runtime_name(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("events", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="events = [1, 2]\ntime = 3\nordinary = {'a': 1}\n",
        step_id="step-generation-shadow",
    )
    shadowed = channel.exec_result()
    assert shadowed["exit"] != "failure", shadowed.get("reason")

    restored = load_namespace(dump_namespace(namespace.durable_value_items()))
    assert restored == {"events": [1, 2], "time": 3, "ordinary": {"a": 1}}

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="del events\ndel time\n",
        step_id="step-generation-unshadow",
        seq=2,
    )
    unshadowed = channel.exec_result()
    assert unshadowed["exit"] != "failure", unshadowed.get("reason")
    assert namespace.durable_value_items() == {"ordinary": {"a": 1}}

    namespace.restore_durable_items(cast(dict[str, object], restored))
    assert namespace["events"] == [1, 2]
    assert namespace["time"] == 3


async def test_using_a_shadowed_runtime_name_as_the_runtime_names_the_remedy(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("events", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="events = []\nevents.increment(1)\n",
        step_id="step-shadow-misuse",
    )

    failed = channel.exec_result()
    assert failed["exit"] == "failure"
    reason = str(failed["reason"])
    assert reason.startswith("Line 2: events.increment(1)\nAttributeError:")
    assert "del events" in reason

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="time = 1\ntime()\n",
        step_id="step-shadow-call-misuse",
        seq=2,
    )
    called = channel.exec_result()
    assert called["exit"] == "failure"
    assert "del time" in str(called["reason"])


async def test_kernel_bound_values_cross_a_generation_as_symbols(
    tmp_path: Path,
) -> None:
    """A restored callable alias still invokes the current Tool and keeps values.

    Serializing the live Tool's context by value would capture subprocess
    resources rather than leave a callable bound to the current runtime.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=("collect = probe.increment\nordinary = {'a': 1}\n"),
        step_id="step-kernel-bound-values",
    )
    exec_result = channel.exec_result()
    assert exec_result["exit"] != "failure", exec_result.get("reason")

    restored = load_namespace(dump_namespace(namespace.durable_value_items()))
    assert isinstance(restored, dict)
    assert restored["ordinary"] == {"a": 1}
    namespace["collect"] = restored["collect"]
    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="collected = await collect(4)\n",
        step_id="step-restored-callable",
        seq=2,
    )
    called = channel.exec_result()
    assert called["exit"] == "normal", called.get("reason")
    assert namespace["collected"] == 5
    assert [call["tool_name"] for call in called["tool_calls"]] == ["probe.increment"]


async def test_importing_a_member_of_a_kernel_module_shadows_that_name(
    tmp_path: Path,
) -> None:
    """`from datetime import datetime` is the module's own member, not a rebind."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    kernel_datetime_module = namespace["datetime"]

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "from datetime import datetime, timezone\n"
            "from time import time\n"
            "reading = time()\n"
            "stamp = datetime.now(timezone.utc)\n"
        ),
        step_id="step-import-member",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] != "failure", exec_result.get("reason")
    assert namespace["datetime"] is kernel_datetime_module.datetime
    assert namespace["timezone"] is not None
    assert isinstance(namespace["reading"], float)
    assert namespace["stamp"] is not None


async def test_a_step_may_await_at_its_top_level(tmp_path: Path) -> None:
    """`await` outside a function is the shape every tool call is written in.

    The step body is executed as a module, where `await` is a syntax error
    without PyCF_ALLOW_TOP_LEVEL_AWAIT; this is the assertion that the flag is
    actually in force on the submitted path.
    """
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    async def produce() -> int:
        return 7

    namespace["produce"] = produce

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="result = await produce()\n",
        step_id="step-top-level-await",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal", exec_result.get("reason")
    assert namespace["result"] == 7


def _probe_module(context: SandboxProcessContext) -> Module:
    return Module(
        ctx=context,
        name="perdura.probe",
        tool_names=["increment"],
        short_name="probe",
        tool_descriptions={"increment": "Increment"},
        tool_signatures={"increment": "await probe.increment(value: int) -> int"},
        tool_instances={"increment": _Increment()},
    )


async def test_an_unawaited_tool_call_names_the_await_it_needs(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="pending = probe.increment(1)\nvalue = await pending.get()\n",
        step_id="step-unawaited-tool-call",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["tool_calls"] == []
    assert not [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request"
        and message.get("name") == "probe.increment"
    ]


def _assert_unawaited_failure(
    exec_result: StepMessage, pending: tuple[UnawaitedCall, ...]
) -> None:
    """UNAWAITED-001/002/003: the failure, its constant signature, its sentence."""

    assert exec_result["exit"] == "failure", exec_result
    assert exec_result["reason"] == UNAWAITED_CALL_SUMMARY
    assert exec_result["failed_line"] is None
    assert exec_result["failure_sentence"] == unawaited_calls_sentence(pending)
    assert exec_result["tool_calls"] == []


async def test_a_bare_suspend_fails_its_step(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "suspend", bind_top_level_tool(_primitive_tool_spec("suspend"), context)
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="x = 1\nsuspend()\n",
        step_id="step-bare-suspend",
    )

    _assert_unawaited_failure(
        channel.exec_result(), (UnawaitedCall(callee="suspend", line=2),)
    )


async def test_a_timed_suspend_carries_its_timeout_to_the_exit(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "suspend", bind_top_level_tool(_primitive_tool_spec("suspend"), context)
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="await suspend(timeout=1)\n",
        step_id="step-timed-suspend",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "suspend"
    assert exec_result["timeout_seconds"] == 1.0


async def test_a_bare_module_tool_and_handle_method_fail_their_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))
    namespace["work"] = WorkItemHandle(
        work_item_id="work-bare",
        context_id=_CONTEXT_ID,
        goal="bare",
        phase=WorkPhase.ACTIVE.value,
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="probe.increment(1)\nwork.withdraw()\n",
        step_id="step-bare-tool-and-handle-method",
    )

    _assert_unawaited_failure(
        channel.exec_result(),
        (
            UnawaitedCall(callee="probe.increment", line=1),
            UnawaitedCall(callee="<WorkItemHandle>.withdraw", line=2),
        ),
    )


@pytest.mark.parametrize(
    ("code", "step_id"),
    [
        (
            "result = 5\nprobe.increment(1)\nreturn result\n",
            "step-unawaited-before-return",
        ),
        (
            "from perdura.abi.execution.sandbox import SuspendSignal\n"
            "probe.increment(1)\n"
            "raise SuspendSignal()\n",
            "step-unawaited-before-suspend",
        ),
    ],
)
async def test_a_pending_call_fails_a_step_that_returns_or_suspends(
    tmp_path: Path, code: str, step_id: str
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(context, namespace, ToolMaps(), code=code, step_id=step_id)

    line = code.splitlines().index("probe.increment(1)") + 1
    _assert_unawaited_failure(
        channel.exec_result(), (UnawaitedCall(callee="probe.increment", line=line),)
    )


async def test_a_call_awaited_later_in_its_block_leaves_the_step_normal(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "pending = probe.increment(1)\n"
            "shown = repr(pending)\n"
            "probed = hasattr(pending, 'shape')\n"
            "value = await pending\n"
        ),
        step_id="step-stored-then-awaited",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal", exec_result.get("reason")
    assert namespace["value"] == 2
    assert namespace["shown"] == "<un-awaited call to probe.increment>"
    assert namespace["probed"] is False
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == [
        "probe.increment"
    ]


async def test_a_raised_error_wins_over_a_pending_call(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="probe.increment(1)\nraise ValueError('boom')\n",
        step_id="step-raise-wins",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert "ValueError" in str(exec_result["reason"])
    assert exec_result["failure_sentence"] is None


async def test_an_uncaught_typed_operation_failure_crosses_with_its_code(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["refuse"],
            short_name="probe",
            tool_descriptions={"refuse": "Refuse"},
            tool_signatures={"refuse": "await probe.refuse() -> int"},
            tool_instances={"refuse": _Refuses()},
        ),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="await probe.refuse()\n",
        step_id="step-typed-refusal",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["failure_code"] == "probe_refused"


async def test_an_untyped_error_crosses_without_a_failure_code(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="raise ValueError('boom')\n",
        step_id="step-untyped-error",
    )

    assert channel.exec_result()["failure_code"] is None


async def test_a_pending_call_does_not_reach_the_next_step(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="pending = probe.increment(1)\n",
        step_id="step-pending-first",
    )
    _assert_unawaited_failure(
        channel.exec_result(), (UnawaitedCall(callee="probe.increment", line=1),)
    )
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="value = await pending\n",
        step_id="step-awaited-later",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal", exec_result.get("reason")
    assert namespace["value"] == 2


async def test_tool_calls_compose_with_sequential_await(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel("probe", _probe_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "gathered = [await probe.increment(1), await probe.increment(2)]\n"
            "single = await probe.increment(10)\n"
        ),
        step_id="step-await-and-gather",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal", exec_result.get("reason")
    assert namespace["gathered"] == [2, 3]
    assert namespace["single"] == 11
    assert [call["tool_name"] for call in exec_result["tool_calls"]] == [
        "probe.increment",
        "probe.increment",
        "probe.increment",
    ]


async def test_dir_exposes_only_public_runtime_names(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace["public_state"] = 1

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="visible = dir()\n",
        step_id="step-dir",
    )

    visible = namespace["visible"]
    assert isinstance(visible, list)
    assert "public_state" in visible
    assert "time" in visible


async def test_user_functions_can_be_added_redefined_and_removed(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    tool_maps = ToolMaps()

    await _submit(
        context,
        namespace,
        tool_maps,
        code="def helper() -> int:\n    return 1\n",
        step_id="step-add",
        seq=1,
    )
    added = dict(tool_maps.signatures)

    await _submit(
        context,
        namespace,
        tool_maps,
        code="async def helper() -> int:\n    return 2\n",
        step_id="step-redefine",
        seq=2,
    )
    redefined = dict(tool_maps.signatures)

    await _submit(
        context,
        namespace,
        tool_maps,
        code="del helper\n",
        step_id="step-remove",
        seq=3,
    )

    assert added == {"helper": "def helper() -> int"}
    assert redefined == {"helper": "async def helper() -> int"}
    assert tool_maps.registered_names == set()


async def test_imported_functions_do_not_become_user_functions(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    tool_maps = ToolMaps()

    await _submit(
        context,
        namespace,
        tool_maps,
        code=(
            "from dataclasses import dataclass, field\n"
            "def helper() -> int:\n"
            '    """Return helper value."""\n'
            "    return 1\n"
        ),
        step_id="step-imported",
    )

    assert tool_maps.registered_names == {"helper"}
    assert tool_maps.signatures == {"helper": "def helper() -> int"}


async def test_many_print_writes_settle_as_one_complete_text_value(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="for index in range(202):\n    print(index)\n",
        step_id="step-print",
    )

    exec_result = channel.exec_result()
    assert exec_result["text_output"] == "".join(f"{index}\n" for index in range(202))
    syscall_names = [
        message.get("name")
        for message in channel.messages
        if message.get("type") == "syscall_request"
    ]
    assert syscall_names == ["entropy.bytes"]
    assert exec_result["exit"] == "normal"


@pytest.mark.parametrize(
    (
        "case_value_1",
        "case_value_2",
        "case_value_3",
        "case_value_4",
        "case_value_5",
        "case_value_6",
    ),
    [
        pytest.param(
            "你好 🌍\n警告 ⚠️完成",
            "normal",
            "text_output",
            "exit",
            "import sys\nprint('你好 🌍')\nsys.stderr.write('警告 ⚠️')\nsys.stderr.flush()\nprint('完成', end='')\nsys.stdout.flush()\n",
            "step-unicode-stream-order",
            id="stdout_and_stderr_unicode_preserve_actual_write_order",
        ),
        pytest.param(
            "failure",
            "Line 2: import perdura_absent_module\nModuleNotFoundError: No module named 'perdura_absent_module'",
            "exit",
            "reason",
            "x = 1\nimport perdura_absent_module\n",
            "step-absent-module",
            id="a_step_that_imports_an_absent_module_states_the_exception",
        ),
        pytest.param(
            "before wait\n",
            "suspend",
            "text_output",
            "exit",
            "from perdura.abi.execution.sandbox import SuspendSignal\nprint('before wait')\nraise SuspendSignal()\n",
            "step-wait-output",
            id="suspend_preserves_text_written_before_wait",
        ),
    ],
)
async def test_stdout_and_stderr_unicode_preserve_actual_write_order(
    tmp_path: Path,
    case_value_1: str,
    case_value_2: str,
    case_value_3: str,
    case_value_4: str,
    case_value_5: str,
    case_value_6: str,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    await _submit(
        context, namespace, ToolMaps(), code=case_value_5, step_id=case_value_6
    )
    exec_result = channel.exec_result()
    assert exec_result[case_value_3] == case_value_1
    assert exec_result[case_value_4] == case_value_2


async def test_none_values_are_never_spuriously_displayed(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "value = 'hidden'\n"
            "def inner():\n"
            "    value\n"
            "    return 3\n"
            "inner()\n"
            "empty = None\n"
            "empty\n"
        ),
        step_id="step-none",
    )

    assert channel.exec_result()["text_output"] == ""
    assert channel.exec_result()["exit"] == "normal"


async def test_terminal_return_finishes_without_displaying_the_value(
    tmp_path: Path,
) -> None:
    """The returned value is delivered as a payload, never displayed as output.

    The binding and the return are two Steps because a return is its own block;
    the block that returns is a bare name over a value an earlier Step already bound.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="answer = 42\n",
        step_id="step-return-bind",
    )
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return answer\n",
        step_id="step-return",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["text_output"] == ""
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == 42


async def test_text_written_before_a_return_survives_in_its_own_step(
    tmp_path: Path,
) -> None:
    """Text written by the Step that did the work reaches the runtime intact.

    Previously one block printed and returned; a return is now its own block,
    so the printing and the returning are separate Steps and the two facts are
    asserted where each one now happens.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('before finish')\n",
        step_id="step-finish-output",
    )

    printing_result = channel.exec_result()
    assert printing_result["text_output"] == "before finish\n"
    assert printing_result["exit"] == "normal"

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return 42\n",
        step_id="step-finish-return",
        seq=2,
    )

    finish_result = channel.exec_result()
    assert finish_result["exit"] == "finish"
    assert _read_finish_payload(finish_result) == 42


async def test_an_underscore_name_lasts_into_the_next_step(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="_q2 = 1\n",
        step_id="step-bind-q2",
        seq=1,
    )
    first = channel.exec_result()
    assert first["exit"] == "normal", first.get("reason")

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="kept = _q2\n",
        step_id="step-read-q2",
        seq=2,
    )
    second = channel.exec_result()
    assert second["exit"] == "normal", second.get("reason")
    assert namespace["_q2"] == 1
    assert namespace["kept"] == 1


async def test_a_failed_step_keeps_an_underscore_name(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="_q2 = 1\nraise RuntimeError('boom')\n",
        step_id="step-failed-q2",
        seq=1,
    )
    failed = channel.exec_result()
    assert failed["exit"] == "failure"
    assert namespace["_q2"] == 1

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="kept = _q2\n",
        step_id="step-read-failed-q2",
        seq=2,
    )
    second = channel.exec_result()
    assert second["exit"] == "normal", second.get("reason")
    assert namespace["kept"] == 1


async def test_an_underscore_function_is_not_a_catalog_tool(tmp_path: Path) -> None:
    context, _channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    tool_maps = ToolMaps()

    await _submit(
        context,
        namespace,
        tool_maps,
        code="def _helper() -> int:\n    return 1\n",
        step_id="step-underscore-helper",
    )

    assert tool_maps.registered_names == set()
    helper = namespace["_helper"]
    assert callable(helper)
    assert helper() == 1


async def test_failure_preserves_text_written_before_exception(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('before failure')\nraise RuntimeError('boom')\n",
        step_id="step-failure-output",
    )

    exec_result = channel.exec_result()
    assert exec_result["text_output"] == "before failure\n"
    assert exec_result["exit"] == "failure"
    assert "RuntimeError: boom" in str(exec_result["reason"])


async def test_a_dotted_import_of_a_bound_runtime_module_names_the_binding(
    tmp_path: Path,
) -> None:
    """IMPORT-BOUND-001: `events` is bound, so the failure names that binding."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace.update_kernel(
        "events",
        Module(context, name="perdura.events", tool_names=[], short_name="events"),
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="import events, events.source.timer as t\n",
        step_id="step-bound-module-import",
    )

    exec_result = channel.exec_result()
    reason = str(exec_result["reason"])
    assert exec_result["exit"] == "failure"
    assert reason.splitlines()[1] == "ModuleNotFoundError: No module named 'events'"


def _work_module(context: SandboxProcessContext) -> Module:
    create = WorkCreateTool()
    return Module(
        context,
        name="perdura.work",
        tool_names=["create"],
        tool_signatures={"create": create.spec.signature},
        short_name="work",
        tool_instances={"create": create},
    )


async def test_a_handle_method_called_on_its_module_fails_at_that_line(
    tmp_path: Path,
) -> None:
    """MODULE-REFUSAL-001: `wait` belongs to the WorkItem Handle, not work."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    HANDLE_CLASS_REGISTRY.register_class(WorkItemHandle)
    namespace.update_kernel("work", _work_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="await work.wait(timeout=300)\n",
        step_id="step-handle-method-on-module",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    error = await _host_step_error(exec_result)
    assert error.category is ErrorCategory.EXECUTION_FAILED
    assert error.location == "agent_code:1"


async def test_a_misspelled_module_tool_fails_at_that_line(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    HANDLE_CLASS_REGISTRY.register_class(WorkItemHandle)
    namespace.update_kernel("work", _work_module(context))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="await work.creat('goal')\n",
        step_id="step-misspelled-module-tool",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    error = await _host_step_error(exec_result)
    assert error.category is ErrorCategory.EXECUTION_FAILED
    assert error.location == "agent_code:1"


@pytest.mark.parametrize(
    "code",
    [
        'raise RunFailed("the Task is impossible")\n',
        'looked = 1\nraise RunFailed("the Task is impossible")\n',
        'raise RunFailed(\n    "the Task is impossible"\n)\n',
        'failure = RunFailed("the Task is impossible")\nraise failure\n',
        # What the Step printed does not hold the raise as it holds a return.
        'print("looked everywhere")\nraise RunFailed("the Task is impossible")\n',
    ],
    ids=["alone", "after-statements", "multi-line", "bound-first", "after-print"],
)
async def test_a_task_failed_raised_as_the_last_top_level_statement_is_taken(
    tmp_path: Path,
    code: str,
) -> None:
    """The raise crosses the sandbox boundary as a Task failure, with its reason."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-task-failed-claim",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["run_failure"] is True
    assert exec_result["reason"] == "the Task is impossible"


@pytest.mark.parametrize(
    "code",
    [
        'if True:\n    raise RunFailed("gave up")\n',
        "try:\n"
        '    raise ValueError("boom")\n'
        "except ValueError:\n"
        '    raise RunFailed("gave up")\n',
        'try:\n    raise RunFailed("gave up")\nfinally:\n    looked = 1\n',
        'for attempt in range(1):\n    raise RunFailed("gave up")\n',
        'def give_up():\n    raise RunFailed("gave up")\n\n\ngive_up()\n',
        'raise RunFailed("gave up")\nlooked = 1\n',
        'if True:\n    raise RunFailed("gave up")\nraise RunFailed("later")\n',
    ],
    ids=[
        "if",
        "except",
        "try-finally",
        "loop",
        "function",
        "followed-by-a-statement",
        "if-before-a-last-raise",
    ],
)
async def test_a_task_failed_that_leaves_the_step_fails_the_goal_wherever_raised(
    tmp_path: Path,
    code: str,
) -> None:
    """An uncaught raise fails the goal from any position, with its own reason."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-task-failed-anywhere",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["run_failure"] is True
    assert exec_result["reason"] == "gave up"


async def test_a_task_failed_the_step_catches_fails_nothing(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='try:\n    raise RunFailed("gave up")\nexcept RunFailed:\n    kept = 1\n',
        step_id="step-task-failed-caught",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"


def _goal_namespace(
    workdir: Path, *, return_contract: object
) -> tuple[SandboxProcessContext, _HostChannel, TaskExecutionNamespace]:
    context, channel, namespace = _sandbox_runtime(workdir)
    namespace.update_kernel("_goal_return", True)
    namespace.update_kernel("_return_contract", return_contract)
    namespace.update_kernel(
        "_return_contract_excerpt",
        None if return_contract is None else return_contract_excerpt(return_contract),
    )
    return context, channel, namespace


@pytest.mark.parametrize(
    "code",
    ["kept = 1\nreturn None\n", "rows = [1]\nrows.append(2)\nreturn\n", "return\n"],
    ids=["after-a-binding", "after-a-call", "alone"],
)
async def test_a_valueless_return_after_other_work_ends_a_goal_without_a_shape(
    tmp_path: Path, code: str
) -> None:
    context, channel, namespace = _goal_namespace(
        tmp_path / "workdir", return_contract=None
    )

    await _submit(
        context, namespace, ToolMaps(), code=code, step_id="step-valueless-return"
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) is None


async def test_a_valueless_return_waits_for_its_steps_unread_output(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _goal_namespace(
        tmp_path / "workdir", return_contract=None
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('looked')\nreturn None\n",
        step_id="step-valueless-after-print",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT


@pytest.mark.parametrize(
    ("code", "return_contract"),
    [
        ("return None\n", int),
        ("kept = 1\nreturn\n", dict),
        ("return 7\n", None),
    ],
    ids=[
        "none-under-a-contract",
        "bare-after-work-under-a-contract",
        "value-without-a-shape",
    ],
)
async def test_a_return_its_shape_refuses_fails_the_step_with_its_own_refusal(
    tmp_path: Path, code: str, return_contract: object
) -> None:
    context, channel, namespace = _goal_namespace(
        tmp_path / "workdir", return_contract=return_contract
    )

    await _submit(
        context, namespace, ToolMaps(), code=code, step_id="step-shape-refused"
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["run_failure"] is False
    assert exec_result["return_contract_refused"] is True
    assert exec_result["failure_sentence"]
    assert exec_result["reason"]


async def test_turn_end_no_longer_exists_as_a_sandbox_name(
    tmp_path: Path,
) -> None:
    """CAT-005:
    turn.end() and its whole kernel boundary are deleted outright, not
    stubbed -- a Step that references `turn` fails as an ordinary NameError,
    the same as any other unbound name, carrying no special block-refusal
    shape and no `exit: "turn_end"` verdict."""
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('work')\nawait turn.end('done')\n",
        step_id="step-turn-end-gone",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert (
        "NameError" in exec_result["reason"] or "not defined" in exec_result["reason"]
    )


async def test_cancellation_spools_text_once_before_process_termination(
    tmp_path: Path,
) -> None:
    """The runtime's own cancellation propagates, and keeps the text it printed."""
    workdir = tmp_path / "workdir"
    context, channel, namespace = _sandbox_runtime(workdir)
    entered = asyncio.Event()

    async def wait_forever() -> None:
        entered.set()
        await asyncio.Event().wait()

    namespace["wait_forever"] = wait_forever
    step = asyncio.create_task(
        _submit(
            context,
            namespace,
            ToolMaps(),
            code="print('before cancel')\nawait wait_forever()\n",
            step_id="step-cancel-output",
        )
    )
    await entered.wait()
    step.cancel()
    await asyncio.gather(step, return_exceptions=True)

    assert step.cancelled()
    assert not [
        message for message in channel.messages if message.get("type") == "exec_result"
    ]
    spool_path = _step_spool_path(context, "step-cancel-output")
    assert spool_path.read_text(encoding="utf-8") == "before cancel\n"
    assert not (workdir / ".perdura" / "step-cancel-output.txt").exists()
    output = context.current_output_buf
    assert isinstance(output, PrintWriter)
    assert output.finish() == "before cancel\n"
    assert output.finish() == "before cancel\n"


async def test_syntax_warnings_run_the_step_and_are_reported_in_its_output(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='pattern = "LIBC_THRUPUT\\|TRACEFILE"\nprint(pattern)\n',
        step_id="step-syntax-warning",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    text_output = str(exec_result["text_output"])
    warning_line, printed = text_output.split("\n", 1)
    assert warning_line.startswith("SyntaxWarning at line 1: ")
    assert "invalid escape sequence" in warning_line
    assert printed == "LIBC_THRUPUT\\|TRACEFILE\n"
    assert namespace["pattern"] == "LIBC_THRUPUT\\|TRACEFILE"


async def test_smart_quotes_are_normalized_before_execution(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="message = “hello”\nprint(message)\n",
        step_id="step-smart-quotes",
    )

    exec_result = channel.exec_result()
    assert exec_result["text_output"] == "hello\n"
    assert exec_result["exit"] == "normal"
    assert namespace["message"] == "hello"


async def test_a_block_with_a_quoted_line_break_runs_as_its_repaired_source(
    tmp_path: Path,
) -> None:
    """A block the sandbox itself has to read again runs and reports as that source.

    A check script or Code Resource program reaches the sandbox without the
    host's completion check, so the sandbox parse is where its quoted line
    break is read as an escape. Its failure names a line of the code that ran.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='text = "first\nsecond"\nprint(text)\nraise ValueError("stop")\n',
        step_id="step-quoted-line-break",
    )

    failed = channel.exec_result()
    assert namespace["text"] == "first\nsecond"
    assert failed["exit"] == "failure"
    assert failed["failed_line"] == 3
    assert str(failed["reason"]).startswith('Line 3: raise ValueError("stop")\n')
    assert str(failed["text_output"]).startswith("first\nsecond\n")


async def test_step_writes_are_visible_to_artifact_validation(tmp_path: Path) -> None:
    """A written artifact is declared by the Step after the one that wrote it.

    A return is its own block, so the write and the return are two Steps; the
    payload the returning Step delivers is byte-for-byte the payload written.
    """

    workdir = tmp_path / "workdir"
    context, channel, namespace = _sandbox_runtime(workdir)
    artifact_path = workdir / "output.txt"

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            f"with open({str(artifact_path)!r}, 'w', encoding='utf-8') as handle:\n"
            "    handle.write('hello from Perdura')\n"
        ),
        step_id="step-artifact-write",
    )

    write_result = channel.exec_result()
    assert write_result["exit"] == "normal"
    assert artifact_path.read_text(encoding="utf-8") == "hello from Perdura"

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return {'_artifact': 'output.txt'}\n",
        step_id="step-artifact",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == {"_artifact": [str(artifact_path)]}
    assert artifact_path.read_text(encoding="utf-8") == "hello from Perdura"


async def test_a_write_and_a_constant_return_share_a_block_and_finish(
    tmp_path: Path,
) -> None:
    """A trailing constant return is taken; the write it shares a block with stands."""

    workdir = tmp_path / "workdir"
    context, channel, namespace = _sandbox_runtime(workdir)
    artifact_path = workdir / "output.txt"

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            f"with open({str(artifact_path)!r}, 'w', encoding='utf-8') as handle:\n"
            "    handle.write('hello from Perdura')\n"
            "return {'_artifact': 'output.txt'}\n"
        ),
        step_id="step-artifact-taken",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == {"_artifact": [str(artifact_path)]}
    assert artifact_path.read_text(encoding="utf-8") == "hello from Perdura"


async def test_a_deciding_and_returning_block_runs_and_fails_at_the_return(
    tmp_path: Path,
) -> None:
    """The failing trajectory's Step 3 in its shortest form.

    It checked what its own generator had necessarily produced and returned in
    the same forward pass. The check runs and its output is recorded, the name
    is bound for the next Step, and the return is not taken: the Agent gets the
    value back as an observation instead of a finished Task.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "x = 'generated report'\n"
            "print('report' in x)\n"
            "assert 'report' in x\n"
            "return x\n"
        ),
        step_id="step-decide-and-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["text_output"] == "True\n"
    assert namespace["x"] == "generated report"
    assert exec_result["failed_line"] == 4

    error = await _host_step_error(exec_result)
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT
    assert error.expected is True
    assert error.location == "agent_code:4"


@pytest.mark.parametrize(
    ("hidden_work", "expected_calls"),
    [
        ("return build_report(paths)\n", [2]),
        ("return [calls.append(1) or path for path in paths]\n", [1, 1]),
        ("return await gather_all()\n", [2]),
    ],
)
async def test_a_return_that_hides_the_work_inside_its_expression_does_the_work_once(
    tmp_path: Path,
    hidden_work: str,
    expected_calls: list[int],
) -> None:
    """The expression is evaluated exactly once, so its effect exists and its value is shown.

    The value is what an Agent needs in order to check it; without evaluating
    the expression there would be nothing to show. The failure names no tool
    call, because the call on the return line succeeded.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "calls = []\n"
            "paths = ['a.txt', 'b.txt']\n"
            "def build_report(items):\n"
            "    calls.append(len(items))\n"
            "    return {'files': len(items)}\n"
            "async def gather_all():\n"
            "    calls.append(2)\n"
            "    return {'files': 2}\n" + hidden_work
        ),
        step_id="step-hidden-work",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["failed_line"] == 9
    assert namespace["calls"] == expected_calls

    error = await _host_step_error(exec_result)
    assert error.expected is True
    assert error.invoked_name is None
    assert error.boundary_refusal is None


@pytest.mark.parametrize(
    "code",
    [
        "x = 1\nif x:\n    return x\ny = 2\n",
        "x = 1\nfor item in [x]:\n    return item\ny = 2\n",
        "x = 1\ntry:\n    return x\nexcept KeyError:\n    return None\ny = 2\n",
    ],
)
async def test_an_early_return_fails_where_it_returns_and_nothing_after_it_runs(
    tmp_path: Path,
    code: str,
) -> None:
    """Python semantics otherwise apply: statements after a reached return do not run."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-early-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result) == ReturnNotTaken(
        reason=ReturnNotTakenReason.NOT_LAST_STATEMENT
    )
    assert namespace["x"] == 1


@pytest.mark.parametrize("take_early_return", [False, True])
@pytest.mark.parametrize("in_exception_handler", [False, True])
async def test_mixed_returns_follow_the_reached_canonical_verdict(
    tmp_path: Path,
    take_early_return: bool,
    in_exception_handler: bool,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    if in_exception_handler:
        code = (
            "effects = []\n"
            "try:\n"
            f"    if {take_early_return}:\n"
            "        raise ValueError('choose handler')\n"
            "    effects.append('body')\n"
            "except ValueError:\n"
            "    effects.append('handler')\n"
            "    return 3\n"
            "finally:\n"
            "    effects.append('finally')\n"
            "return 7\n"
        )
        early_line = 8
        expected_effects = (
            ["handler", "finally"] if take_early_return else ["body", "finally"]
        )
    else:
        code = (
            "effects = []\n"
            f"if {take_early_return}:\n"
            "    effects.append('early')\n"
            "    return 3\n"
            "effects.append('after')\n"
            "return 7\n"
        )
        early_line = 4
        expected_effects = ["early"] if take_early_return else ["after"]

    await _submit(
        context, namespace, ToolMaps(), code=code, step_id="step-mixed-return"
    )

    exec_result = channel.exec_result()
    assert namespace["effects"] == expected_effects
    if take_early_return:
        assert exec_result["exit"] == "failure"
        assert exec_result["failed_line"] == early_line
        assert _return_not_taken(exec_result) == ReturnNotTaken(
            reason=ReturnNotTakenReason.NOT_LAST_STATEMENT
        )
        error = await _host_step_error(exec_result)
        assert error.expected is True
        assert error.location == f"agent_code:{early_line}"
    else:
        assert exec_result["exit"] == "finish"
        assert _read_finish_payload(exec_result) == 7


async def test_a_valid_final_return_still_waits_for_output_after_an_unreached_return(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="if False:\n    return 3\nprint('review me')\nreturn 7\n",
        step_id="step-mixed-return-output",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["failed_line"] == 4
    assert exec_result["text_output"] == "review me\n"
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT


async def test_a_later_valid_return_replaces_a_caught_early_return_verdict(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="try:\n    return 3\nexcept BaseException:\n    caught = True\nreturn 7\n",
        step_id="step-mixed-return-replacement",
    )

    exec_result = channel.exec_result()
    assert namespace["caught"] is True
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == 7


async def test_a_return_that_is_never_reached_fails_nothing(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="x = 1\nif x is None:\n    return None\ny = 2\n",
        step_id="step-unreached-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert namespace["y"] == 2


async def test_a_swallowed_not_taken_return_still_fails_the_step(
    tmp_path: Path,
) -> None:
    """The verdict is recorded before the signal is raised, so a handler cannot erase it."""

    workdir = tmp_path / "workdir"
    context, channel, namespace = _sandbox_runtime(workdir)
    marker = workdir / "before.txt"

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            f"open({str(marker)!r}, 'w', encoding='utf-8').close()\n"
            "value = {'k': 1}\n"
            "handled = False\n"
            "try:\n"
            "    return value\n"
            "except BaseException:\n"
            "    handled = True\n"
        ),
        step_id="step-swallowed-not-taken",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["failed_line"] == 5
    assert namespace["handled"] is True
    assert marker.exists()


async def test_a_not_taken_return_states_its_value_and_the_way_forward(
    tmp_path: Path,
) -> None:
    """The sentence read back from a real failed Step: line, work, value, next block."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="report = {'flight': 'AA1', 'seats': 3}\nreturn {**report}\n",
        step_id="step-not-taken-sentence",
    )

    error = await _host_step_error(channel.exec_result())

    assert error.expected is True
    assert error.location == "agent_code:2"
    assert _return_not_taken(channel.exec_result()) == _name_from_this_step("report")


async def test_a_long_value_is_cut_at_the_show_bound_and_the_sentence_says_so(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="rows = ['row-%d' % index for index in range(120)]\nreturn rows[:]\n",
        step_id="step-not-taken-long",
    )

    error = await _host_step_error(channel.exec_result())
    assert error.expected is True
    expected = python_value_text(namespace["rows"])

    (request,) = _syscall_requests(channel, "observation.show")
    observed = request["arguments"]["text"]
    assert isinstance(observed, str)
    assert observed.partition("\n")[2] == expected
    assert _return_not_taken(channel.exec_result()) == _name_from_this_step("rows")


def _syscall_requests(channel: _HostChannel, name: str) -> list[StepMessage]:
    return [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request" and message.get("name") == name
    ]


class _RefusingShowChannel(_HostChannel):
    """A host that refuses the one operation a value row is minted through."""

    def send_multipart(self, parts: list[bytes]) -> None:
        message = json.loads(parts[1].decode("utf-8"))
        if (
            message.get("type") != "syscall_request"
            or message.get("name") != "observation.show"
        ):
            super().send_multipart(parts)
            return
        self.messages.append(message)
        context = self.context
        if context is None:
            raise RuntimeError("_RefusingShowChannel: context is not bound")
        pending = context.pending_syscalls.get(str(message["operation_id"]))
        if pending is None or pending.done():
            return
        pending.set_result(
            {
                "operation_id": message["operation_id"],
                "outcome": {
                    "kind": "failed",
                    "error": {
                        "category": "policy",
                        "code": "tool_denied",
                        "developer": {"summary": "show is not permitted for this Task"},
                        "agent_sentence": "show is not permitted for this Task",
                        "details": {},
                    },
                },
            }
        )


async def test_a_not_taken_return_mints_its_value_as_a_show_observation(
    tmp_path: Path,
) -> None:
    """The value is its own Mailbox item, minted through the show mechanism.

    The runtime is a second caller of the syscall `show(value)` makes: the full
    text rides as labelled `text`, with the host applying ordinary character paging,
    and the failure sentence names the row by that label.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="rows = ['row-%d' % index for index in range(120)]\nreturn rows[:]\n",
        step_id="step-value-row",
    )

    (request,) = _syscall_requests(channel, "observation.show")
    text = python_value_text(namespace["rows"])
    arguments = request["arguments"]
    observed = arguments["text"]
    assert isinstance(observed, str)
    assert observed.partition("\n")[2] == text
    exec_result = channel.exec_result()
    assert channel.messages.index(request) < channel.messages.index(exec_result)

    error = await _host_step_error(exec_result)
    assert error.expected is True
    assert error.location == "agent_code:2"


async def test_a_swallowed_not_taken_return_still_mints_its_value(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="try:\n    return {'k': 1}\nexcept BaseException:\n    pass\n",
        step_id="step-swallowed-value-row",
    )

    (request,) = _syscall_requests(channel, "observation.show")
    observed = request["arguments"]["text"]
    assert isinstance(observed, str)
    assert observed.partition("\n")[2] == '{"k": 1}'


async def test_a_refused_value_row_never_costs_the_failure(tmp_path: Path) -> None:
    """A denied `show` degrades to no row and no row clause; the Step fails the same."""

    channel = _RefusingShowChannel()
    context = _sandbox_context(tmp_path / "workdir", channel)
    set_sandbox_ctx(SandboxCtxBus(context))
    namespace = TaskExecutionNamespace(
        context,
        kernel_ns=build_system_namespace(context, [], {}),
    )
    context.namespace_ref = namespace

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="report = {'flight': 'AA1'}\nreturn {**report}\n",
        step_id="step-refused-value-row",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["failed_line"] == 2
    error = await _host_step_error(exec_result)
    assert error.expected is True
    assert error.location == "agent_code:2"
    assert _return_not_taken(exec_result) == _name_from_this_step("report")


async def test_only_a_not_taken_return_mints_a_value_row(tmp_path: Path) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="report = {'checked': 3}\n",
        step_id="step-bind",
    )
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return report\n",
        step_id="step-conforming-return",
        seq=2,
    )

    assert _syscall_requests(channel, "observation.show") == []


_ADMITTED_RETURN_PRELUDE = (
    "report = {'checked': 3}\n"
    "paths = ['a.txt', 'b.txt']\n"
    "results = [10, 20]\n"
    "first = 'first'\n"
    "second = 'second'\n"
    "total = 7\n"
    "failed = 2\n"
    "checked = 3\n"
    "ok = True\n"
)


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        ("return report\n", {"checked": 3}),
        ("return 42\n", 42),
        ("return None\n", None),
        ("return\n", None),
        ("return {'ok': True}\n", {"ok": True}),
        ("return total.real\n", 7),
        ("return results[0]\n", 10),
        ("return {'a': paths[0], 'b': total}\n", {"a": "a.txt", "b": 7}),
        ("return first, second\n", ("first", "second")),
        ("return total - failed\n", 5),
        ("return f'{checked} of {total} verified'\n", "3 of 7 verified"),
        ("return report if ok else None\n", {"checked": 3}),
        ("return [*paths, first]\n", ["a.txt", "b.txt", "first"]),
    ],
)
async def test_every_lone_return_of_a_pure_expression_over_held_names_finishes(
    tmp_path: Path,
    code: str,
    payload: object,
) -> None:
    """A value composed of names an earlier Step bound, with no call, finishes."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=_ADMITTED_RETURN_PRELUDE,
        step_id="step-admitted-prelude",
    )
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-admitted-return",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == payload


@pytest.mark.parametrize(
    ("code", "reason", "constructs"),
    [
        (
            "return {'n': len(paths), 'p': str(first)}\n",
            ReturnNotTakenReason.PRODUCED_VALUE,
            [(ReturnConstructKind.CALL, "len"), (ReturnConstructKind.CALL, "str")],
        ),
        (
            "return [path.upper() for path in paths]\n",
            ReturnNotTakenReason.PRODUCED_VALUE,
            [
                (ReturnConstructKind.COMPREHENSION, None),
                (ReturnConstructKind.CALL, "path.upper"),
            ],
        ),
        (
            "return (lambda: total)()\n",
            ReturnNotTakenReason.PRODUCED_VALUE,
            [(ReturnConstructKind.CALL, None), (ReturnConstructKind.LAMBDA, None)],
        ),
        (
            "paths.sort()\nreturn paths[0]\n",
            ReturnNotTakenReason.NAME_FROM_THIS_STEP,
            [(ReturnConstructKind.NAME, "paths")],
        ),
        (
            "total = total + 1\nreturn {'total': total}\n",
            ReturnNotTakenReason.NAME_FROM_THIS_STEP,
            [(ReturnConstructKind.NAME, "total")],
        ),
        (
            "import json\nreturn json.decoder.__name__\n",
            ReturnNotTakenReason.NAME_FROM_THIS_STEP,
            [(ReturnConstructKind.NAME, "json")],
        ),
    ],
)
async def test_a_return_that_calls_or_reads_a_name_this_step_bound_is_not_taken(
    tmp_path: Path,
    code: str,
    reason: ReturnNotTakenReason,
    constructs: list[tuple[ReturnConstructKind, str | None]],
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=_ADMITTED_RETURN_PRELUDE,
        step_id="step-admitted-prelude",
    )
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-not-taken-return",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    not_taken = _return_not_taken(exec_result)
    assert not_taken.reason is reason
    assert [(c.kind, c.name) for c in not_taken.constructs] == constructs


async def test_a_block_that_calls_suspend_is_not_constrained(tmp_path: Path) -> None:
    """RETURN-BLOCK-007: `suspend()` is unconstrained by this condition.

    The block writes a file and parks; it holds no top-level return, so the
    condition never runs and both the write and the suspension stand.
    """

    workdir = tmp_path / "workdir"
    context, channel, namespace = _sandbox_runtime(workdir)
    parked_path = workdir / "parked.txt"

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "from perdura.abi.execution.sandbox import SuspendSignal\n"
            f"with open({str(parked_path)!r}, 'w', encoding='utf-8') as handle:\n"
            "    handle.write('parked')\n"
            "raise SuspendSignal()\n"
        ),
        step_id="step-suspend-unconstrained",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "suspend"
    assert parked_path.read_text(encoding="utf-8") == "parked"


@pytest.mark.parametrize(
    "submission_kind",
    [SandboxSubmissionKind.CODE_RESOURCE],
)
async def test_only_an_agent_step_body_is_judged_for_its_return_shape(
    tmp_path: Path,
    submission_kind: SandboxSubmissionKind,
) -> None:
    """A Code Resource program runs its multi-statement body and returns its value."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="checked = 41\nreturn checked + 1\n",
        step_id=f"step-{submission_kind.value}",
        submission_kind=submission_kind,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == 42
    assert namespace["checked"] == 41


@pytest.mark.parametrize(
    ("code", "return_line", "printed"),
    [
        ("print('looked')\nreturn {'ok': True}\n", 2, "looked\n"),
        ("import sys\nsys.stdout.write('raw')\nreturn 'done'\n", 3, "raw"),
        (
            "def describe():\n    print('from a helper')\ndescribe()\nreturn 'done'\n",
            4,
            "from a helper\n",
        ),
        (
            "import sys\nsys.stderr.write('diagnostic')\nreturn 'done'\n",
            3,
            "diagnostic",
        ),
    ],
)
async def test_a_return_reached_after_the_step_printed_is_not_taken(
    tmp_path: Path,
    code: str,
    return_line: int,
    printed: str,
) -> None:
    """A Step that ends its Task delivers its text to no later Step.

    The value is one the return rule admits, so what holds the return is the
    Step's own text, read where the return is reached: however the text got
    there and on whichever stream, the Step fails at the return and keeps the
    text for the next Step.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-printed-then-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT
    assert exec_result["failed_line"] == return_line
    assert exec_result["text_output"] == printed
    assert len(_syscall_requests(channel, "observation.show")) == 1
    error = await _host_step_error(exec_result)
    assert error.expected is True
    assert error.location == f"agent_code:{return_line}"


async def test_a_return_reached_after_the_step_showed_something_is_not_taken(
    tmp_path: Path,
) -> None:
    """A show is counted where it crosses the kernel, not where it is written."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    namespace["probe_show"] = partial(
        sys_call, context, "observation.show", {"text": "shown"}
    )

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="await probe_show()\nreturn 'done'\n",
        step_id="step-showed-then-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT
    assert exec_result["failed_line"] == 2
    assert exec_result["text_output"] == ""


@pytest.mark.parametrize(
    ("code", "payload"),
    [
        ("if False:\n    print('never')\nreturn 'done'\n", "done"),
        ("total = sum(range(4))\nreturn {'ok': True}\n", {"ok": True}),
    ],
)
async def test_a_return_reached_with_no_step_output_finishes(
    tmp_path: Path,
    code: str,
    payload: object,
) -> None:
    """Output that was never produced holds nothing."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=code,
        step_id="step-no-output-then-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == payload


async def test_output_of_an_earlier_step_does_not_hold_a_later_return(
    tmp_path: Path,
) -> None:
    """The next Step has read what this one printed; its lone return is taken."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('looked')\nreturn 'done'\n",
        step_id="step-held-return",
    )
    assert channel.exec_result()["exit"] == "failure"
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return 'done'\n",
        step_id="step-return-alone",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == "done"


async def test_a_lone_return_whose_own_source_warns_still_finishes(
    tmp_path: Path,
) -> None:
    """A warning about the submitted source is not output the block produced.

    The runtime writes it into the Step's text before the block runs. Were it
    to hold the return, the same lone `return` would be held on every attempt:
    the warning is about the very literal being returned.
    """

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='return "C:\\dir"\n',
        step_id="step-warned-lone-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert str(exec_result["text_output"]).startswith("SyntaxWarning at line 1: ")
    assert _read_finish_payload(exec_result) == "C:\\dir"


async def test_a_block_that_prints_under_a_source_warning_is_still_held(
    tmp_path: Path,
) -> None:
    """The warning excuses nothing the block itself wrote after it."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='print("looked")\nreturn "C:\\dir"\n',
        step_id="step-warned-printing-return",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result) == _UNREAD_OUTPUT
    assert exec_result["failed_line"] == 2


async def test_a_lone_return_of_a_name_bound_under_a_warning_emits_nothing(
    tmp_path: Path,
) -> None:
    """The warning belongs to the Step whose source carried the literal."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code='pattern = "LIBC\\|TRACE"\n',
        step_id="step-warned-binding",
    )
    binding_result = channel.exec_result()
    assert binding_result["exit"] == "normal"
    assert str(binding_result["text_output"]).startswith("SyntaxWarning at line 1: ")
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return pattern\n",
        step_id="step-return-warned-name",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert exec_result["text_output"] == ""
    assert _read_finish_payload(exec_result) == "LIBC\\|TRACE"


@pytest.mark.parametrize(
    "submission_kind",
    [SandboxSubmissionKind.CODE_RESOURCE],
)
async def test_only_an_agent_step_return_waits_for_its_output(
    tmp_path: Path,
    submission_kind: SandboxSubmissionKind,
) -> None:
    """A Code Resource program prints and finishes with its value."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('checked')\nreturn 42\n",
        step_id=f"step-printing-{submission_kind.value}",
        submission_kind=submission_kind,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert exec_result["text_output"] == "checked\n"
    assert _read_finish_payload(exec_result) == 42


async def _host_step_error(exec_result: StepMessage) -> StepError:
    """Read one failed Step's typed error at the host end of the same boundary.

    `deserialize_result` is the real host side of the IPC seam this file's
    `_HostChannel` already stands in for: the sandbox emits the failure as an
    exec_result and the host reconstructs it into a `StepError`.
    """

    outcome = await deserialize_result(_FailedStepProcess(), exec_result)
    if not isinstance(outcome, SandboxFailedOutcome):
        raise AssertionError(f"expected a failed outcome, got {type(outcome).__name__}")
    return outcome.step_error


class _FailedStepProcess:
    """The exec-result process fields `deserialize_result` reads, and nothing else."""

    def __init__(self) -> None:
        self._on_shm_consumed = None
        self._runtime_identity = _RUNTIME_IDENTITY
        self._context_id = _CONTEXT_ID
        self._run_id = _RUN_ID
        self._exec_trace_context = None
        self._exec_canonical_code: str | None = None


def _register_wait_requests(channel: _HostChannel) -> list[StepMessage]:
    return [
        message
        for message in channel.messages
        if message.get("type") == "syscall_request"
        and message.get("name") == "work.register_wait"
    ]


_PENDING_HANDLE = PendingHandleReference(
    handle_type="ShellInvocationHandle", operation_id="op-pending"
)


async def test_uncaught_pending_handle_not_ready_fails_the_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    context.configure_active_work_items(("work-1",))
    namespace["pending_handle"] = _PENDING_HANDLE

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="raise HandleNotReady('not ready', handle=pending_handle)\n",
        step_id="step-uncaught-handle-not-ready",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert "HandleNotReady" in str(exec_result["reason"])
    assert _register_wait_requests(channel) == []


async def test_caught_handle_not_ready_that_continues_does_not_park(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    context.configure_active_work_items(("work-1",))
    namespace["pending_handle"] = _PENDING_HANDLE

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "try:\n"
            "    raise HandleNotReady('not ready', handle=pending_handle)\n"
            "except HandleNotReady:\n"
            "    print('fallback')\n"
        ),
        step_id="step-caught-handle-not-ready",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "normal"
    assert exec_result["text_output"] == "fallback\n"
    assert _register_wait_requests(channel) == []


async def test_uncaught_structural_handle_not_ready_stays_failure(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    context.configure_active_work_items(("work-1",))

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code=(
            "raise HandleNotReady("
            '"Handle has no operation_id; get() cannot read a result; '
            "handle_type='X'\")\n"
        ),
        step_id="step-structural-handle-not-ready",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert "HandleNotReady" in str(exec_result["reason"])
    assert _register_wait_requests(channel) == []


# Each raise is line 2, after a binding the failure must not take with it. The
# runtime raises none of these into Agent frames, so each is the Agent's own
# program error, reported the way an IndexError is.
_AGENT_RAISED_BASE_EXCEPTIONS = (
    pytest.param("raise SystemExit(1)", "SystemExit", id="system-exit"),
    pytest.param("exit()", "SystemExit", id="exit-builtin"),
    pytest.param("import sys; sys.exit(2)", "SystemExit", id="sys-exit"),
    pytest.param("raise KeyboardInterrupt", "KeyboardInterrupt", id="keyboard"),
    pytest.param("raise GeneratorExit", "GeneratorExit", id="generator-exit"),
    pytest.param("raise BaseException('own')", "BaseException", id="bare-base"),
    pytest.param(
        "raise BaseExceptionGroup('grouped', [SystemExit(3)])",
        "BaseExceptionGroup",
        id="group",
    ),
)


async def _submit_capturing_escape(
    context: SandboxProcessContext,
    namespace: TaskExecutionNamespace,
    *,
    code: str,
    step_id: str,
) -> BaseException | None:
    """Submit, and hand back anything that escaped instead of letting it end pytest."""
    try:
        await _submit(context, namespace, ToolMaps(), code=code, step_id=step_id)
    except BaseException as escaped:
        return escaped
    return None


@pytest.mark.parametrize(("raising_line", "type_name"), _AGENT_RAISED_BASE_EXCEPTIONS)
async def test_an_agent_raised_base_exception_is_an_ordinary_step_failure(
    tmp_path: Path,
    raising_line: str,
    type_name: str,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    escaped = await _submit_capturing_escape(
        context,
        namespace,
        code=f"marker = 'kept'\n{raising_line}\n",
        step_id="step-agent-raised-base-exception",
    )

    assert escaped is None, repr(escaped)
    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure", exec_result
    reason = str(exec_result["reason"])
    assert reason.startswith(f"Line 2: {raising_line}\n{type_name}"), reason
    assert exec_result["failed_line"] == 2
    assert namespace["marker"] == "kept"


_OMIT = object()
_PRODUCTION_COMPUTE_DEADLINE_SECONDS = 60.0


def _exec_message(
    context: SandboxProcessContext,
    *,
    step_id: str,
    seq: int = 1,
    code: str = "print('ok')\n",
    overrides: dict[str, object] | None = None,
) -> StepMessage:
    message: StepMessage = {
        "seq": seq,
        "submission_token": step_id,
        "submission_kind": SandboxSubmissionKind.AGENT_STEP.value,
        "first_operation_ordinal": FIRST_SANDBOX_OPERATION_ORDINAL,
        "code": code,
        "line_offset": 1,
        "deadline_at": time.time() + _PRODUCTION_COMPUTE_DEADLINE_SECONDS,
        "kill_at": time.time() + _PRODUCTION_COMPUTE_DEADLINE_SECONDS + 5.0,
        "text_output_spool": _step_spool_path(context, step_id)
        .relative_to(Path(context.runtime_artifacts_root))
        .as_posix(),
    }
    for key, value in (overrides or {}).items():
        if value is _OMIT:
            del message[key]
        else:
            message[key] = value
    return message


_PREPARE_FAULTS = (
    pytest.param({"submission_token": ""}, id="empty-submission-token"),
    pytest.param({"submission_token": _OMIT}, id="missing-submission-token"),
    pytest.param(
        {"first_operation_ordinal": 0},
        id="wrong-first-operation-ordinal",
    ),
    pytest.param({"deadline_at": 0}, id="non-positive-deadline-at"),
    pytest.param({"text_output_spool": _OMIT}, id="missing-text-output-spool"),
    pytest.param(
        {"text_output_spool": "/abs/spool.txt"},
        id="absolute-text-output-spool",
    ),
    pytest.param(
        {"text_output_spool": "../escape.txt"},
        id="parent-escaping-text-output-spool",
    ),
    pytest.param({"submission_kind": _OMIT}, id="missing-submission-kind"),
    pytest.param({"submission_kind": "not-a-kind"}, id="unknown-submission-kind"),
)


@pytest.mark.parametrize("overrides", _PREPARE_FAULTS)
async def test_a_malformed_exec_message_fails_at_once(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    """Prepare-rejected exec writes one failed exec_result."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    message = _exec_message(
        context,
        step_id="step-malformed-exec",
        overrides=overrides,
    )

    escaped: BaseException | None = None
    try:
        await asyncio.wait_for(
            exec_step_flow(message, namespace, context, ToolMaps()),
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        )
    except BaseException as error:
        escaped = error

    assert escaped is None, repr(escaped)
    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    reason = str(exec_result["reason"])
    assert "_prepare_step_runtime" in reason, reason
    assert type(exec_result.get("execution_sequence")) is int
    assert exec_result["execution_sequence"] >= 1
    step_error = await _host_step_error(exec_result)
    assert step_error.developer.summary == reason


async def test_a_well_formed_exec_still_runs_after_a_prepare_fault(
    tmp_path: Path,
) -> None:
    """A prepare fault is a failed Step; the sandbox still runs the next exec."""

    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    malformed = _exec_message(
        context,
        step_id="step-malformed-then-well-formed",
        overrides={"submission_kind": _OMIT},
    )

    await asyncio.wait_for(
        exec_step_flow(malformed, namespace, context, ToolMaps()),
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    failed = channel.exec_result()
    assert failed["exit"] == "failure"

    channel.messages.clear()
    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('still-runs')\n",
        step_id="step-after-prepare-fault",
        seq=2,
    )
    follow_up = channel.exec_result()
    assert follow_up["exit"] == "normal"
    assert follow_up["text_output"] == "still-runs\n"


pytestmark = pytest.mark.contract_family("runtime.sandbox")


@pytest.mark.parametrize(
    ("code", "executed", "exit_kind"),
    [
        ("assert True", True, "normal"),
        ("assert False, 'broken'", True, "failure"),
        ("if False:\n    assert False", False, "normal"),
        ("text = 'assert False'", False, "normal"),
        ("def check():\n    assert True", False, "normal"),
        ("def check():\n    assert True\ncheck()", True, "normal"),
        (
            "class Check:\n    def run(self):\n        assert True\nCheck().run()",
            True,
            "normal",
        ),
        ("for i in range(3):\n    assert i < 3", True, "normal"),
        ("try:\n    assert False\nexcept AssertionError:\n    pass", True, "normal"),
        (
            "visits = []\nassert not visits.append(1)\nsize = len(visits)",
            True,
            "normal",
        ),
    ],
)
async def test_executed_assertions_cross_the_sandbox_boundary(
    tmp_path: Path,
    code: str,
    executed: bool,
    exit_kind: str,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    await _submit(context, namespace, ToolMaps(), code=code, step_id="assert-step")
    result = channel.exec_result()
    assert result["exit"] == exit_kind
    assert result["assert_executed"] is executed
    outcome = await deserialize_result(_FailedStepProcess(), result)
    assert outcome.assert_executed is executed
    if "visits" in namespace:
        assert namespace["size"] == 1


async def test_assertions_in_retained_functions_belong_to_the_calling_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")
    for seq, code, expected in [
        (1, "def check():\n    assert True", False),
        (2, "check()", True),
        (3, "value = 1", False),
    ]:
        await _submit(
            context,
            namespace,
            ToolMaps(),
            code=code,
            step_id=f"assert-step-{seq}",
            seq=seq,
        )
        assert channel.exec_result()["assert_executed"] is expected
        channel.messages.clear()


async def test_asserting_function_restores_against_the_current_runtime(
    tmp_path: Path,
) -> None:
    source, channel, namespace = _sandbox_runtime(tmp_path / "source")
    await _submit(
        source,
        namespace,
        ToolMaps(),
        code="def check():\n    assert True",
        step_id="define-check",
    )
    payload = dump_namespace(namespace.durable_value_items())
    target, target_channel, restored_namespace = _sandbox_runtime(tmp_path / "target")
    restored = load_namespace(payload)
    if not isinstance(restored, dict):
        raise TypeError("Expected restored namespace values")
    restored_namespace.restore_durable_items(restored)
    await _submit(
        target,
        restored_namespace,
        ToolMaps(),
        code="check()",
        step_id="call-check",
        seq=2,
    )
    result = target_channel.exec_result()
    assert result["exit"] == "normal"
    assert result["assert_executed"] is True
    assert source.step_assert_executed is False


async def _dispatch_exec_and_settle(
    context: SandboxProcessContext,
    namespace: TaskExecutionNamespace,
    *,
    code: str,
    step_id: str,
) -> None:
    """Send an ``exec`` command through the sandbox dispatcher and await its task."""

    loop = asyncio.get_running_loop()
    dispatch_command(
        {
            "type": "exec",
            "seq": 1,
            "submission_token": step_id,
            "submission_kind": SandboxSubmissionKind.AGENT_STEP.value,
            "first_operation_ordinal": FIRST_SANDBOX_OPERATION_ORDINAL,
            "code": code,
            "line_offset": 1,
            "deadline_at": time.time() + 30.0,
            "kill_at": time.time() + 35.0,
            "text_output_spool": _step_spool_path(context, step_id)
            .relative_to(Path(context.runtime_artifacts_root))
            .as_posix(),
        },
        context,
        namespace,
        ToolMaps(),
        loop,
    )
    task = context.exec_task
    assert task is not None
    await asyncio.wait({task}, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert task.done()


async def test_a_failure_the_report_cannot_describe_still_fails_the_step_at_once(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    # The exception cannot be turned into text, so the ordinary failure report
    # raises too. The Host must still hear of a failed Step now, not at the
    # step deadline.
    await _dispatch_exec_and_settle(
        context,
        namespace,
        code=(
            "class Unprintable(Exception):\n"
            "    def __str__(self):\n"
            "        raise ValueError('no text')\n"
            "raise Unprintable()\n"
        ),
        step_id="step-unprintable",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert exec_result["deadline_stop"] is False
    assert exec_result["run_failure"] is False
    error = await _host_step_error(exec_result)
    assert error.category is not ErrorCategory.RESOURCE_EXHAUSTED

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="print('still-runs')\n",
        step_id="step-after-unprintable",
        seq=2,
    )
    assert channel.messages[-1]["exit"] == "normal"


async def test_a_name_taken_from_an_awaited_call_is_returned_in_a_later_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="async def two():\n    return 2\n\ncount = await two()\nreturn count\n",
        step_id="step-unseen-value",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "failure"
    assert _return_not_taken(exec_result).reason is ReturnNotTakenReason.UNSEEN_VALUE
    channel.messages.clear()

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="return count\n",
        step_id="step-seen-value",
        seq=2,
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == 2


async def test_a_name_from_a_synchronous_call_is_returned_in_the_same_step(
    tmp_path: Path,
) -> None:
    context, channel, namespace = _sandbox_runtime(tmp_path / "workdir")

    await _submit(
        context,
        namespace,
        ToolMaps(),
        code="count = len(['a', 'b'])\nreturn count\n",
        step_id="step-sync-value",
    )

    exec_result = channel.exec_result()
    assert exec_result["exit"] == "finish"
    assert _read_finish_payload(exec_result) == 2
