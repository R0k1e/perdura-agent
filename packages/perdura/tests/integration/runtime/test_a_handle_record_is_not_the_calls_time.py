"""The runtime recording a Handle is not time the submitting call spent.

A Step's `web.download` returns a Handle: the provider starts the transfer and
asks its ContextActor to commit the Handle operation's request. That commit is the
runtime's own work, and on a starved Host it can take longer than one second,
the shortest class ceiling. Neither that commit nor the call's own local work
may stop the call as `OperationOutcomeUnknown` once the provider has finished.

The ContextActor's commit of that one Command is held here for longer than one
second, which is what CPU starvation does to it. Everything else is the real
public path: the HTTP SDK, a real sandbox, the real Web tool and a local origin.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.syscall.commands import RECORD_SYSCALL_REQUEST
from perdura.kernel.syscall.messages import SyscallRequested

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.handles")

_ORIGIN_HOST = "0.0.0.0"
_FILENAME = "recorded.bin"
_BODY = b"recorded body\n"

_INLINE_CEILING_SECONDS = SyscallCeiling.INLINE.seconds
assert _INLINE_CEILING_SECONDS is not None
# Longer than the shortest class ceiling, and far inside what the Step has
# available, so the Step deadline cannot be the bound that fires.
_HELD_COMMIT_SECONDS = _INLINE_CEILING_SECONDS + 0.5


class _Origin:
    """Answers one file at once."""

    def __init__(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(_BODY)))
                self.end_headers()
                self.wfile.write(_BODY)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{_ORIGIN_HOST}:{self.port}/{_FILENAME}"

    def __enter__(self) -> _Origin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._server.shutdown()
        self._server.server_close()


# The Step reads its transfer before it returns. An unread readiness that
# commits after the Run has returned is new input and starts another Run, so
# without the read the outcome would depend on which side of the return the
# readiness lands; a read in its own Step consumes it either way.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one fixture data download with repr-quoted URL and fixed filename, a JSON download-ID report and a read of the downloaded result; no dependency resolver or installer is generated.",
)
def _download_program(url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Starting one transfer.",
        f"""transfer = await web.download({url!r}, filename={_FILENAME!r}).handle()
report = {{"download_id": transfer.download_id}}
await transfer
"""
        + written_report_return(),
    )


class _HeldHandleRequestCommit:
    """Hold the ContextActor's commit of a Handle operation's request Command.

    Only the Handle operation's own request is held -- its id is the one the
    driver minted with a `handle:` prefix -- so the submitting syscall's
    dispatcher records, which run outside the call's ceiling, are untouched.
    """

    def __init__(self) -> None:
        self.held = 0
        self._process = SQLiteMessageLog.commit_batch

    async def __call__(self, log, *, command_name, messages, **arguments):
        if command_name == RECORD_SYSCALL_REQUEST and any(
            isinstance(message.data, SyscallRequested)
            and str(message.data.operation_id).startswith("handle:")
            for message in messages
        ):
            self.held += 1
            await anyio.sleep(_HELD_COMMIT_SECONDS)
        return await self._process(
            log, command_name=command_name, messages=messages, **arguments
        )


@pytest.mark.anyio
async def test_a_slow_handle_record_still_returns_its_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    held_commit = _HeldHandleRequestCommit()

    async def commit(log, **arguments):
        return await held_commit(log, **arguments)

    monkeypatch.setattr(SQLiteMessageLog, "commit_batch", commit)
    with _Origin() as origin:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_download_program(origin.url),),
        ):
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "start a transfer while the runtime records it slowly",
                )

                steps = await read_test_context_steps(store_root, run.context_id)
                assert held_commit.held == 1
                step_errors = [step.error for step in steps if step.error is not None]
                assert step_errors == []
                report = await read_written_json_object(
                    store_root,
                    run.context_id,
                    context="slow handle record run output",
                )
                download_id = report["download_id"]
                assert isinstance(download_id, str) and download_id, report
