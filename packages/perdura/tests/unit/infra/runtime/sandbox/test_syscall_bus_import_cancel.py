"""Cancellation during sandbox value import neither leaks nor frees early."""

from __future__ import annotations

import asyncio
import contextvars
import threading

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.python_value import PythonValueTransfer
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.primitive.identities import ContextId

_ACTIVE_GATE: tuple[threading.Event, threading.Event, threading.Event] | None = None
_PROBE_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "test_import_python_value_probe_var", default="unset"
)


def _read_probe_contextvar() -> str:
    return _PROBE_VAR.get()


class _ContextVarProbe:
    def __reduce__(self) -> tuple[object, tuple[()]]:
        return (_read_probe_contextvar, ())


def _reconstruct_while_holding_gate() -> str:
    gate = _ACTIVE_GATE
    if gate is None:
        raise RuntimeError("test gate not installed")
    entered, release, finished = gate
    entered.set()
    if not release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
        raise TimeoutError("test gate was not released")
    finished.set()
    return "decoded"


class _GateProbe:
    def __reduce__(self) -> tuple[object, tuple[()]]:
        return (_reconstruct_while_holding_gate, ())


@pytest.mark.asyncio
async def test_import_python_value_cancel_waits_for_thread_and_drops_entry() -> None:
    """Cancelling import_python_value waits for load_namespace and leaves no entry."""

    global _ACTIVE_GATE
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    _ACTIVE_GATE = (entered, release, finished)

    payload = dump_namespace(_GateProbe())
    uid = "op-cancel-probe"
    ctx = SandboxProcessContext(
        patch={},
        workdir=".",
        private_root=".",
        runtime_identity="test-cancel-import",
        context_id=ContextId("acancel000001"),
        run_id=None,
    )
    ctx.arrived_values[uid] = payload
    bus = SandboxCtxBus(ctx)
    transfer = PythonValueTransfer(shared_memory_uid=uid)

    try:
        task = asyncio.create_task(bus.import_python_value(transfer))
        # Wait deterministically until the worker thread is inside load_namespace.
        await asyncio.to_thread(entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert entered.is_set()
        assert uid not in ctx.arrived_values

        task.cancel()
        # Drive several event-loop turns; the task must NOT return while the
        # worker thread is still reading the payload.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done(), (
            "import_python_value returned CancelledError while load_namespace "
            "was still reading the payload in the worker thread"
        )
        assert not finished.is_set()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

        assert finished.is_set()
        assert uid not in ctx.arrived_values
    finally:
        release.set()
        _ACTIVE_GATE = None


@pytest.mark.asyncio
async def test_import_python_value_propagates_contextvars_to_worker_thread() -> None:
    """Context variables set before import_python_value are seen during decode."""

    payload = dump_namespace(_ContextVarProbe())
    uid = "op-contextvar-probe"
    ctx = SandboxProcessContext(
        patch={},
        workdir=".",
        private_root=".",
        runtime_identity="test-contextvar-import",
        context_id=ContextId("actxvar000001"),
        run_id=None,
    )
    ctx.arrived_values[uid] = payload
    bus = SandboxCtxBus(ctx)
    transfer = PythonValueTransfer(shared_memory_uid=uid)

    token = _PROBE_VAR.set("visible-in-worker")
    try:
        value = await bus.import_python_value(transfer)
    finally:
        _PROBE_VAR.reset(token)

    assert value == "visible-in-worker"
