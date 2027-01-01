"""Own a real Host process and SIGKILL only after its injected cut acknowledges."""

from __future__ import annotations

import multiprocessing
import signal
import threading
import traceback
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path

import anyio

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

type HostCrashWorker = Callable[[Path, Connection, str], None]


def hold_host_at_cut(connection: Connection, evidence: bytes) -> None:
    connection.send_bytes(b"cut:" + evidence)
    threading.Event().wait()


def _run_worker(
    worker: HostCrashWorker, root: Path, connection: Connection, cut: str
) -> None:
    try:
        worker(root, connection, cut)
    except BaseException:
        connection.send_bytes(b"error:" + traceback.format_exc().encode())
        raise
    finally:
        connection.close()


async def kill_host_at_cut(
    worker: HostCrashWorker,
    root: Path,
    cut: str,
    *,
    kill_first: Callable[[bytes], None] | None = None,
) -> bytes:
    """Kill a held Host and return its evidence.

    ``kill_first`` reads that evidence and kills another process just before the
    Host. The Host is held, so it cannot answer that death before its own.
    """

    context = multiprocessing.get_context("spawn")
    receiving, sending = context.Pipe(duplex=False)
    process = context.Process(target=_run_worker, args=(worker, root, sending, cut))
    process.start()
    sending.close()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            payload = await anyio.to_thread.run_sync(
                receiving.recv_bytes, abandon_on_cancel=True
            )
        assert payload.startswith(b"cut:"), payload.decode(errors="replace")
        assert process.is_alive()
        if kill_first is not None:
            kill_first(payload.removeprefix(b"cut:"))
        process.kill()
        await anyio.to_thread.run_sync(process.join, 10)
        assert process.exitcode == -signal.SIGKILL
        return payload.removeprefix(b"cut:")
    finally:
        if process.is_alive():
            process.kill()
        await anyio.to_thread.run_sync(process.join, 10)
        receiving.close()
        process.close()
