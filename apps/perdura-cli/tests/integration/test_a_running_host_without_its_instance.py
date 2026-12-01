"""A live Host whose Instance data was deleted is refused in one line."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.subprocess_environment import host_subprocess_environment
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("cli.public")


class _HealthyHost(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def host_origin() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthyHost)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The arguments are fixed public instance-status commands over an already prepared runtime; the scenario removes instance data, not dependencies.",
)
@pytest.mark.parametrize(
    "arguments",
    [("start", "--no-open"), ("dashboard", "--no-open")],
    ids=["start", "dashboard"],
)
async def test_a_live_holder_with_no_instance_data_is_named_without_a_traceback(
    tmp_path: Path, host_origin: str, arguments: tuple[str, ...]
) -> None:
    instance = tmp_path / "instance"
    holder = InstanceLockHolder(
        pid=os.getpid(),
        started_at=time.time(),
        runtime_id="deleted-instance-holder",
        listen_origin=host_origin,
    )
    with InstanceLock(path=instance_lock_path(instance), holder=holder):
        completed = await anyio.run_process(
            [sys.executable, "-m", "perdura", "--instance", str(instance), *arguments],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
            check=False,
        )

    assert completed.returncode != 0
    stderr = completed.stderr.decode()
    error_lines = stderr.strip().splitlines()
    assert len(error_lines) == 1, stderr
    assert str(holder.pid) in error_lines[0]
