"""One web request is one Operation: sent at most once, ended exactly once."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from helpers.tool_sandbox_lane_support import network_endpoint_rule
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.permission import PermissionRulesDraft
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import ContextId
from perdura.sdk._generated.models import NetworkNamespace

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.sandbox")]

_HOST = "127.0.0.1"


class _Origin:
    """Answers at once, or for /held only once it is released, and counts."""

    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.release = threading.Event()
        origin = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                origin.hits[self.path] += 1
                if self.path.startswith("/held"):
                    origin.release.wait()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                except OSError:
                    return

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_HOST, 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])

    @contextmanager
    def serving(self) -> Iterator[_Origin]:
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self.release.set()
            self._server.shutdown()
            self._server.server_close()
            thread.join()


def _allowed(port: int) -> PermissionRulesDraft:
    return PermissionRulesDraft(
        rules=[
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=_HOST,
                port=port,
            )
        ]
    )


def _recorded_ends(run: RecordedRun) -> list[str]:
    """The id of every end fact in the Context's log."""

    names = {str(name) for name in CALL_END_MESSAGE_NAMES}
    path = context_store_path(run.store_root, run.context_id)
    with sqlite3.connect(path) as database:
        return [
            str(message_id)
            for message_id, name in database.execute(
                "SELECT message_id, name FROM message_log"
            )
            if name in names
        ]


async def test_a_request_ends_once_however_it_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel, timeout and completion each win alone, and together one wins."""

    with _Origin().serving() as origin:
        base = f"http://{_HOST}:{origin.port}"
        code = f"""
import asyncio

async def ended(handle):
    try:
        return (await handle)['status_code']
    except (OperationCancelled, OperationTimedOut) as error:
        return type(error).__name__

async def cancels(handle):
    return (await handle.cancel())['status'] == 'cancelled'

cancelled = web.request('GET', {base + "/held/cancel"!r})
assert await cancels(cancelled)
assert await ended(cancelled) == 'OperationCancelled'
assert not await cancels(cancelled)

late = web.request('GET', {base + "/held/late"!r}, timeout=0.5)
assert await ended(late) == 'OperationTimedOut'
assert not await cancels(late)

done = web.request('GET', {base + "/done"!r})
assert await ended(done) == 200
assert not await cancels(done)

for index in range(12):
    handle = web.request('GET', {base + "/race/"!r} + str(index))
    won, first = await asyncio.gather(cancels(handle), ended(handle))
    assert first == ('OperationCancelled' if won else 200), (won, first)
    assert await ended(handle) == first
True  # perdura-test: report returned
"""
        run = await run_and_record(
            tmp_path / "instance",
            monkeypatch,
            (execute_python_turn("Stop requests in every way.", code),),
            task="stop web requests",
            permissions=_allowed(origin.port),
        )
    requests = [
        operation
        for operation in run.state.operations.operations
        if operation.request.name == "web.request"
    ]
    assert len(requests) == 15, [str(op.error) for op in requests if op.error]
    assert [operation.outcome for operation in requests[:3]] == [
        OperationOutcome.CANCELLED,
        OperationOutcome.TIMED_OUT,
        OperationOutcome.SUCCEEDED,
    ]
    # Every end in the log is the end of its own Operation: none has a second.
    assert sorted(_recorded_ends(run)) == sorted(
        str(operation.terminal_message_id)
        for operation in run.state.operations.operations
    )
    assert max(origin.hits.values()) == 1


def _web_request(payloads: list[bytes]) -> NativeOperationRecord | None:
    for payload in payloads:
        record = NativeOperationRecord.model_validate_json(
            unpack_record_payload(payload)
        )
        if record.request.name == "web.request":
            return record
    return None


def _killed_around_a_commit(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host before or after the commit that starts or ends the request."""

    side, stage = cut.split(" ")
    port = int((root.parent / "port").read_text())
    commit = aiosqlite.Connection.commit
    wanted = OperationPhase.EXECUTING if stage == "start" else OperationPhase.SETTLED

    async def commit_at_cut(database: aiosqlite.Connection) -> None:
        try:
            rows = await database.execute_fetchall(
                "SELECT payload_json FROM actor_state_record WHERE partition IN "
                "('context.operation', 'context.operation_history')"
            )
        except sqlite3.OperationalError:
            rows = []
        record = _web_request([row[0] for row in rows])
        reached = record is not None and record.phase is wanted
        if reached and side == "before":
            hold_host_at_cut(connection, record.model_dump_json().encode())
        await commit(database)
        if reached:
            hold_host_at_cut(connection, record.model_dump_json().encode())

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            await run_and_record(
                root,
                monkeypatch,
                (
                    execute_python_turn(
                        "Send one request.",
                        f"await web.request('GET', 'http://{_HOST}:{port}/once')\n"
                        "True  # perdura-test: report returned",
                    ),
                ),
                task="send one request",
                permissions=_allowed(port),
            )
        raise AssertionError(f"The request missed its cut: {cut}")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cut", "sent", "outcome"),
    [
        ("before start", 0, None),
        ("after start", 0, OperationOutcome.OUTCOME_UNKNOWN),
        ("before end", 1, OperationOutcome.OUTCOME_UNKNOWN),
        ("after end", 1, OperationOutcome.SUCCEEDED),
    ],
)
async def test_a_killed_host_never_sends_a_request_again(
    tmp_path: Path, cut: str, sent: int, outcome: OperationOutcome | None
) -> None:
    root = tmp_path / "instance"
    with _Origin().serving() as origin:
        (tmp_path / "port").write_text(str(origin.port))
        killed = NativeOperationRecord.model_validate_json(
            await kill_host_at_cut(_killed_around_a_commit, root, cut)
        )
        assert origin.hits["/once"] == sent
        reopened = create_test_http_app(root)
        async with reopened.router.lifespan_context(reopened):
            server = host_server_state(reopened)

            def settled(state: ContextState) -> bool:
                return not state.code_runs.running and all(
                    operation.phase is OperationPhase.SETTLED
                    for operation in state.current_operations.operations
                )

            await wait_for_context_state(
                server,
                context_id=killed.context_id,
                predicate=settled,
                what="the interrupted request to settle",
            )
            state = await server.services.runtime.snapshot(ContextId(killed.context_id))
        found = state.operations.get(killed.operation_id)
        assert (None if found is None else found.outcome) == outcome
        assert origin.hits["/once"] == sent
