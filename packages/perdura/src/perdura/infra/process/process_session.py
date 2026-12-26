"""Release the supported workload session, including shell job-control groups."""

from __future__ import annotations

import asyncio
import os
import signal
from contextlib import suppress
from pathlib import Path
from time import monotonic, sleep

import psutil
from anyio import CapacityLimiter, to_thread
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    kill_process_identity,
    process_identity_still_alive,
    same_process,
    wait_for_process_identity_exit,
)

_END_SECONDS = 5.0
_END_POLL_SECONDS = 0.01


def owned_session_members(identity: ProcessIdentity) -> tuple[ProcessIdentity, ...]:
    current_leader = capture_process_identity(identity.pid)
    if current_leader is not None and current_leader != identity:
        return ()
    members: list[ProcessIdentity] = []
    if current_leader == identity and process_identity_still_alive(identity):
        members.append(identity)
    for process in psutil.process_iter():
        try:
            if os.getsid(process.pid) != identity.pid:
                continue
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            member = capture_process_identity(process.pid)
            if member is None:
                continue
            if member == identity:
                continue
            if member.started_before(identity):
                continue
            members.append(member)
        except (ProcessLookupError, psutil.NoSuchProcess):
            continue
    members.sort(key=lambda member: member.pid != identity.pid)
    return tuple(members)


def signal_owned_session(
    identity: ProcessIdentity, signal_number: int
) -> tuple[ProcessIdentity, ...]:
    members = owned_session_members(identity)
    for member in members:
        try:
            process = psutil.Process(member.pid)
            if capture_process_identity(member.pid) == member:
                process.send_signal(signal_number)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            raise PermissionError(f"cannot signal owned process {member.pid}") from None
    return members


def kill_owned_session(identity: ProcessIdentity) -> tuple[ProcessIdentity, ...]:
    return signal_owned_session(identity, signal.SIGKILL)


def _holds(pid: int, mark: str) -> bool:
    try:
        return any(
            os.path.realpath(held.path) == mark
            for held in psutil.Process(pid).open_files()
        )
    except psutil.Error:
        return False


def end_recorded_session(recorded: ProcessIdentity, mark: Path) -> bool:
    """End a recorded process and its session; False when some of it may run on.

    The record can be of any age, and the number of a process that has ended is
    given out again. The recorded process is known by its start. Where that
    does not decide, or the process is gone, its session is ended only if one of
    the processes in it holds ``mark``, which every process of the Instance
    inherits.

    A process that made a session of its own is not found here, nor when its
    command ends or its Host stops.
    """

    known: bool | None = None
    live = capture_process_identity(recorded.pid)
    if live is not None:
        known = same_process(recorded, live)
        if known is False:
            # The number is given out again only after the whole session ended.
            return True
        recorded = live
    members = owned_session_members(recorded)
    if not members:
        return True
    if known is None:
        held = os.path.realpath(mark)
        if not any(_holds(member.pid, held) for member in members):
            return False
    # Again until none is left: a process may start another while it is ended.
    while members:
        for member in members:
            with suppress(PermissionError):
                kill_process_identity(member)
        deadline = monotonic() + _END_SECONDS
        while any(process_identity_still_alive(member) for member in members):
            if monotonic() > deadline:
                return False
            sleep(_END_POLL_SECONDS)
        members = owned_session_members(recorded)
    return True


async def release_owned_session(
    identity: ProcessIdentity,
    owned: set[ProcessIdentity],
    *,
    scan_capacity: CapacityLimiter,
) -> None:
    while members := await to_thread.run_sync(
        kill_owned_session, identity, limiter=scan_capacity
    ):
        owned.update(members)
        await asyncio.gather(
            *(wait_for_process_identity_exit(member) for member in members)
        )
