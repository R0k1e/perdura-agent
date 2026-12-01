"""Release the supported workload session, including shell job-control groups."""

from __future__ import annotations

import asyncio
import os
import signal

import psutil
from anyio import CapacityLimiter, to_thread
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
    wait_for_process_identity_exit,
)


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
            if member.create_time < identity.create_time:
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
