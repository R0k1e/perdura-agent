"""Behavior: a sandbox capability probe that is slow still proves the sandbox.

A loaded machine makes every probe child slower to answer. The Host resolves
its sandbox once at start, so a probe failing from slowness alone would run the
whole Host without the OS sandbox it can hold. Each probe child's exit here
reaches the Host only after a long jump of the held loop clock, after every
wait on it is armed, and the platform's real probes still resolve the OS
boundary.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import platform
import shutil
from pathlib import Path

import pytest
from helpers.held_loop_clock import HeldLoopClock, held_loop_clock
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import (
    BrokerSpawnedProcess,
    ExitOutcome,
    ProcessBroker,
)
from perdura.infra.process.protocol import (
    BrokerProcessId,
    ManagedProcessKind,
    ProcessStreamMode,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    prepared_constructor_problem,
)

pytestmark = pytest.mark.contract_family("runtime.work")

# Past every probe's former fixed deadline (5 s and 30 s). The home probe runs
# two children inside one backstop, so two of these stay short of it.
_PROBE_DELAY_SECONDS = LAUNCH_BACKSTOP_SECONDS / 3


def _os_sandbox_unavailable() -> str | None:
    system = platform.system()
    if system == "Darwin":
        return None if shutil.which("sandbox-exec") else "sandbox-exec is absent"
    if system == "Linux":
        if any(shutil.which(tool) is None for tool in ("bwrap", "nft", "ip")):
            return "the Linux sandbox needs bwrap, nft and ip"
        problem = prepared_constructor_problem()
        return None if problem is None else f"the host is unprepared: {problem[0]}"
    return f"{system} has no OS sandbox"


def _settle_from(
    source: asyncio.Future[ExitOutcome], late: asyncio.Future[ExitOutcome]
) -> None:
    if late.done():
        return
    if source.cancelled():
        late.cancel()
    elif (error := source.exception()) is not None:
        late.set_exception(error)
    else:
        late.set_result(source.result())


class _ProbesAnswerLate:
    """A broker port whose probe children's exits arrive after a long jump."""

    def __init__(self, broker: ProcessBroker, clock: HeldLoopClock) -> None:
        self._broker = broker
        self._clock = clock
        self.delayed = 0

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        process_kind: ManagedProcessKind,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: ProcessStreamMode,
        stdout: ProcessStreamMode,
        stderr: ProcessStreamMode,
        new_session: bool,
        inherited_descriptors: tuple[int, ...],
        cwd_descriptor: int | None = None,
    ) -> BrokerSpawnedProcess:
        spawned = await self._broker.spawn(
            argv,
            process_kind=process_kind,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
            inherited_descriptors=inherited_descriptors,
            cwd_descriptor=cwd_descriptor,
        )
        if process_kind is not ManagedProcessKind.PROBE:
            return spawned
        self.delayed += 1
        loop = asyncio.get_running_loop()
        late: asyncio.Future[ExitOutcome] = loop.create_future()

        def answer_late(source: asyncio.Future[ExitOutcome]) -> None:
            self._clock.advance(_PROBE_DELAY_SECONDS)
            # Two turns later, so a timer the jump made due runs first.
            loop.call_soon(loop.call_soon, _settle_from, source, late)

        spawned.exited.add_done_callback(answer_late)
        return dataclasses.replace(spawned, exited=late)

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None:
        self._broker.signal_nowait(
            process_id, signal_number, process_group=process_group
        )


async def test_a_slow_capability_probe_resolves_the_os_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unavailable = _os_sandbox_unavailable()
    if unavailable is not None:
        pytest.skip(unavailable)
    # A kernel identity of this test's own, so no proof kept by an earlier
    # resolution in this process answers in place of the probe.
    kernel = os.uname()
    monkeypatch.setattr(
        os,
        "uname",
        lambda: os.uname_result(
            (
                kernel.sysname,
                kernel.nodename,
                str(tmp_path),
                kernel.version,
                kernel.machine,
            )
        ),
    )

    async with ProcessBroker.running() as broker:
        with held_loop_clock() as clock:
            port = _ProbesAnswerLate(broker, clock)
            registry = ProcessRegistry(port)
            try:
                boundary = await ProcessBoundaryResolver(
                    registry, scratch=process_scratch_for_tests()
                ).resolve()
            finally:
                await registry.shutdown_all()

    assert port.delayed > 0
    assert boundary.degradation is None, boundary.degradation
    assert boundary.kind in {ProcessBoundaryKind.SEATBELT, ProcessBoundaryKind.BWRAP}
