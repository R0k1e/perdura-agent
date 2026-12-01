"""Pre-booted sandbox interpreters that no Task has bound yet.

Starting a sandbox interpreter is mostly importing the trusted runtime. A
spare does that ahead of need: it is started from the sealed runtime with the
Host-wide sandbox environment, imports what the bootstrap imports, and waits
on its private spawn endpoint holding no Task data. The next launch with the
same command and environment binds it instead of starting a process. The
binding gives the spare that Task's working directory, environment and
Seatbelt profile, and the spare applies the profile to itself before anything
of the Task runs, so it is confined exactly as a `sandbox-exec -p` launch of
that profile. The Host then confirms the bound process is sandboxed before
accepting its view.

Only Seatbelt can confine a running process, so spares exist only on macOS;
bwrap builds its namespaces before the interpreter starts, and a Linux launch
always starts its own process. A spare is used once and replaced, never kept
for a Context, and every spare is ended when the Host stops.
"""

from __future__ import annotations

import array
import asyncio
import ctypes
import json
import socket
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass

from loguru import logger
from perdura.abi.plugin.provider_stream_liveness import provider_stop_marked
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.runtime.sandbox.bootstrap_view import bootstrap_view_channel
from perdura.infra.runtime.sandbox.isolated_bootstrap import (
    SPARE_ARGUMENT,
    SPARE_BIND,
)

_SPARE_REAP_BUDGET_SECONDS = 5.0


@dataclass(frozen=True)
class SpareLaunch:
    """What a launch would start: the bootstrap command and its environment.

    The environment is the Host-wide one, without any Task's identity, files
    or variables; a spare started from it holds nothing of a Context.
    """

    command: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]

    @classmethod
    def of(
        cls, command: tuple[str, ...], environment: Mapping[str, str]
    ) -> SpareLaunch:
        return cls(command=command, environment=tuple(sorted(environment.items())))


@dataclass(frozen=True)
class BoundSpare:
    """A spare after its binding was sent: the process and its spawn endpoint."""

    process: ManagedProcess
    channel: socket.socket


@dataclass
class _Spare:
    launch: SpareLaunch
    process: ManagedProcess
    channel: socket.socket


def seatbelt_confines(pid: int) -> bool:
    """Whether the kernel holds the process under a Seatbelt sandbox."""
    if sys.platform != "darwin":
        return False
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    check = library.sandbox_check
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    check.restype = ctypes.c_int
    return check(pid, None, 0) == 1


class SpareSandboxProcesses:
    """At most `capacity` unbound spares, replaced after each binding."""

    def __init__(self, *, registry: ProcessRegistry, capacity: int) -> None:
        self._registry = registry
        self._capacity = capacity if sys.platform == "darwin" else 0
        self._spares: list[_Spare] = []
        self._starting: set[asyncio.Task[None]] = set()
        self._ending: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._capacity > 0 and not self._closed

    def bind(
        self,
        launch: SpareLaunch,
        *,
        cwd: str,
        environment: Mapping[str, str],
        profile: str,
    ) -> BoundSpare | None:
        """Bind a live spare of exactly this launch, or return None."""
        if not self.enabled:
            return None
        chosen: _Spare | None = None
        for spare in list(self._spares):
            if spare.launch == launch and spare.process.is_alive and chosen is None:
                chosen = spare
                self._spares.remove(spare)
            elif spare.launch != launch or not spare.process.is_alive:
                # A spare of another launch, or one that has died, is replaced.
                self._spares.remove(spare)
                self._end(spare)
        self.replenish(launch)
        if chosen is None:
            return None
        binding = json.dumps(
            {"cwd": cwd, "environment": dict(environment), "profile": profile}
        ).encode("utf-8")
        with tempfile.TemporaryFile() as source:
            source.write(binding)
            source.flush()
            source.seek(0)
            chosen.channel.sendmsg(
                [SPARE_BIND],
                [
                    (
                        socket.SOL_SOCKET,
                        socket.SCM_RIGHTS,
                        array.array("i", [source.fileno()]),
                    )
                ],
            )
        return BoundSpare(process=chosen.process, channel=chosen.channel)

    def replenish(self, launch: SpareLaunch) -> None:
        """Start spares of this launch in the background up to capacity."""
        if not self.enabled or provider_stop_marked():
            return
        missing = self._capacity - len(self._spares) - len(self._starting)
        loop = asyncio.get_running_loop()
        for _ in range(max(0, missing)):
            task = loop.create_task(self._start(launch), name="sandbox-spare-start")
            self._starting.add(task)
            task.add_done_callback(self._starting.discard)

    async def _start(self, launch: SpareLaunch) -> None:
        receiver, sender = bootstrap_view_channel()
        try:
            process = await ManagedProcess.spawn_bootstrap(
                (*launch.command, SPARE_ARGUMENT),
                view_export=sender,
                registry=self._registry,
                cwd="/",
                env=dict(launch.environment),
            )
        except asyncio.CancelledError:
            receiver.close()
            raise
        except Exception as error:
            receiver.close()
            logger.warning("[sandbox] spare start failed: {!r}", error)
            return
        finally:
            sender.close()
        spare = _Spare(launch=launch, process=process, channel=receiver)
        if self._closed or provider_stop_marked():
            self._end(spare)
            return
        self._spares.append(spare)

    def _end(self, spare: _Spare) -> None:
        async def end() -> None:
            try:
                await spare.process.hard_kill(wait_timeout=_SPARE_REAP_BUDGET_SECONDS)
            finally:
                spare.channel.close()

        task = asyncio.get_running_loop().create_task(end(), name="sandbox-spare-end")
        self._ending.add(task)
        task.add_done_callback(self._ending.discard)

    async def aclose(self) -> None:
        """End every spare and every start in flight; start no more."""
        self._closed = True
        starting = tuple(self._starting)
        for task in starting:
            task.cancel()
        await asyncio.gather(*starting, return_exceptions=True)
        for spare in self._spares:
            self._end(spare)
        self._spares.clear()
        await asyncio.gather(*tuple(self._ending), return_exceptions=True)


__all__ = [
    "BoundSpare",
    "SpareLaunch",
    "SpareSandboxProcesses",
    "seatbelt_confines",
]
