"""One web search is one Operation: asked at most once, ended exactly once.

A local HTTP server stands for the keyed search service and counts what it is
asked. The Agent's code, the Host, its store and the process that is killed are
real.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    WAIT_FOR_RESULT_SECONDS,
    ScriptedTurn,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.search_configuration import configure_search
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.runtime.effects.running import EffectRow
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import OperationEnd
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

pytestmark = pytest.mark.anyio

_HOST = "127.0.0.1"
_KEY = "fixture-tavily-key"  # pragma: allowlist secret
_SEARCH = "web.search_start"


class _SearchService:
    """Answers a query at once, a held one once it is released, and counts."""

    def __init__(self) -> None:
        self.asked: Counter[str] = Counter()
        self.keys: set[str | None] = set()
        self.reached = threading.Event()
        self.release = threading.Event()
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                query = json.loads(self.rfile.read(length))["query"]
                service.keys.add(self.headers["Authorization"])
                service.asked[query] += 1
                if query.startswith("held"):
                    service.reached.set()
                    service.release.wait()
                status = 429 if query == "refused" else 200
                body = json.dumps(
                    {
                        "results": [
                            {
                                "title": "First",
                                "url": f"https://found.example/{query}",
                                "content": "A snippet",
                            }
                        ]
                    }
                    if status == 200
                    else {"error": "rate limit"}
                ).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    return

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_HOST, 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])

    @contextmanager
    def serving(self) -> Iterator[_SearchService]:
        thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self.release.set()
            self._server.shutdown()
            self._server.server_close()
            thread.join()

    async def is_reached(self) -> None:
        assert await anyio.to_thread.run_sync(
            self.reached.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )


class _ToLocalService(httpx.AsyncHTTPTransport):
    """Carries the request a search made to the local service."""

    def __init__(self, port: int) -> None:
        super().__init__()
        self._port = port

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.tavily.com"
        request.url = httpx.URL(f"http://{_HOST}:{self._port}/search")
        return await super().handle_async_request(request)


def _searches_reach(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    def client(self: object, egress: object, endpoint: str) -> httpx.AsyncClient:
        del self, egress, endpoint
        return httpx.AsyncClient(
            transport=_ToLocalService(port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients, "get_search", client
    )


@asynccontextmanager
async def _searching_workspace(
    root: Path, monkeypatch: pytest.MonkeyPatch, port: int, *turns: ScriptedTurn
) -> AsyncIterator[tuple[LaneHost, str]]:
    """A Host whose searches use the local service, and an Agent at work on it."""

    _searches_reach(monkeypatch, port)
    async with scripted_inference(root, monkeypatch, turns), open_lane_host(root) as h:
        await configure_search(h.app, provider=WebSearchProvider.TAVILY, api_key=_KEY)
        created = await h.http.post(
            "/api/v1/contexts",
            headers=headers("search-workspace", "search-workspace"),
            json={
                "instructions": "Search the web.",
                "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
            },
        )
        assert created.status_code == 200, created.text
        yield h, str(created.json()["context_id"])


def _searches(state: ContextView) -> list[NativeOperationRecord]:
    return [item for item in state.operations if item.request.name == _SEARCH]


async def _once(host: LaneHost, context_id: str, predicate, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _code_has_ended(host: LaneHost, context_id: str) -> ContextView:
    state = await _once(
        host,
        context_id,
        lambda view: view.code_run_ends and not view.open_code_runs,
        "the code to end",
    )
    end = state.code_run_ends[0]
    assert end.outcome is CodeRunOutcome.SUCCEEDED, end.traceback
    return state


def _recorded_ends(root: Path, context_id: str) -> list[str]:
    names = {str(name) for name in CALL_END_MESSAGE_NAMES}
    with sqlite3.connect(context_store_path(root, ContextId(context_id))) as database:
        return [
            str(message_id)
            for message_id, name in database.execute(
                "SELECT message_id, name FROM message_log"
            )
            if name in names
        ]


async def test_a_search_ends_once_however_it_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel, timeout, refusal and an answer each end it, and only one does."""

    code = """
import asyncio

async def ended(handle):
    try:
        return (await handle)['results'][0]['url']
    except (OperationCancelled, OperationTimedOut, OperationFailed) as error:
        return type(error).__name__, str(error)

async def cancels(handle):
    return (await handle.cancel())['status'] == 'cancelled'

cancelled = web.search('held cancel')
assert await cancels(cancelled)
name, text = await ended(cancelled)
assert name == 'OperationCancelled' and 'web.search was cancelled' in text, text
assert not await cancels(cancelled)

late = web.search('held late', timeout=0.5)
name, text = await ended(late)
assert name == 'OperationTimedOut', text
assert 'web.search ran out of time after 0.5 seconds' in text, text
assert not await cancels(late)

name, text = await ended(web.search('refused'))
assert name == 'OperationFailed' and 'rate limit' in text, text

found = web.search('done')
assert await found == {
    'query': 'done',
    'results': [
        {
            'rank': 1,
            'title': 'First',
            'url': 'https://found.example/done',
            'snippet': 'A snippet',
        }
    ],
}
assert not await cancels(found)

for index in range(12):
    handle = web.search('race' + str(index))
    won, first = await asyncio.gather(cancels(handle), ended(handle))
    assert (first[0] == 'OperationCancelled') is won, (won, first)
    assert await ended(handle) == first
"""
    root = tmp_path / "instance"
    with _SearchService().serving() as service:
        async with _searching_workspace(
            root,
            monkeypatch,
            service.port,
            code_tool_turn("Search in every way.", code, wait=WAIT_FOR_RESULT_SECONDS),
            "Searched.",
        ) as (host, context_id):
            state = await _code_has_ended(host, context_id)
    searches = _searches(state)
    assert len(searches) == 16
    assert [item.outcome for item in searches[:4]] == [
        OperationOutcome.CANCELLED,
        OperationOutcome.TIMED_OUT,
        OperationOutcome.FAILED,
        OperationOutcome.SUCCEEDED,
    ]
    # Every end in the log is the end of its own Operation: none has a second.
    assert sorted(_recorded_ends(root, context_id)) == sorted(
        str(operation.terminal_message_id) for operation in state.operations
    )
    assert max(service.asked.values()) == 1
    assert service.keys == {f"Bearer {_KEY}"}


async def test_a_cancelled_search_no_longer_says_that_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = aiosqlite.Connection.commit

    async def slow_commit(database: aiosqlite.Connection) -> None:
        await anyio.sleep(0.05)
        await commit(database)

    code = """
asked = await web.search('held').handle()
assert (await asked.cancel())['status'] == 'cancelled'
state = await asked.state()
assert state['outcome'] == 'cancelled', state
"""
    with _SearchService().serving() as service:
        async with _searching_workspace(
            tmp_path / "instance",
            monkeypatch,
            service.port,
            code_tool_turn("Cancel a search.", code),
            "Cancelled.",
        ) as (host, context_id):
            monkeypatch.setattr(aiosqlite.Connection, "commit", slow_commit)
            await _code_has_ended(host, context_id)


async def test_an_answer_that_cannot_be_recorded_leaves_the_search_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    end = EffectRow.end

    async def refuse_the_result(self: EffectRow, ended: OperationEnd) -> None:
        call = self.unrecorded
        if (
            ended.outcome is OperationOutcome.SUCCEEDED
            and call is not None
            and call.request.request.name == _SEARCH
        ):
            raise RuntimeError("the store is full")
        await end(self, ended)

    monkeypatch.setattr(EffectRow, "end", refuse_the_result)
    code = """
try:
    await web.search('done')
    raise AssertionError('no result was recorded')
except OperationOutcomeUnknown as error:
    assert 'may or may not have taken effect' in str(error), str(error)
"""
    with _SearchService().serving() as service:
        async with _searching_workspace(
            tmp_path / "instance",
            monkeypatch,
            service.port,
            code_tool_turn("Search once.", code),
            "Searched.",
        ) as (host, context_id):
            state = await _code_has_ended(host, context_id)
    (search,) = _searches(state)
    assert search.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert service.asked == {"done": 1}


_HELD = code_tool_turn(
    "Start a search.", "asked = await web.search('held').handle()\nNone"
)


async def test_a_paused_context_still_gets_the_answer_it_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _SearchService().serving() as service:
        async with _searching_workspace(
            tmp_path / "instance", monkeypatch, service.port, _HELD, "Started."
        ) as (host, context_id):
            await service.is_reached()
            state = await _code_has_ended(host, context_id)
            paused = await host.sdk.contexts.pause(
                SdkContextId(context_id),
                PublicContextControlRequest(
                    expected_revision=state.record.control_revision
                ),
                idempotency_key=IdempotencyKey("pause-while-answering"),
            )
            assert isinstance(paused, Success), paused
            service.release.set()
            state = await _once(
                host,
                context_id,
                lambda view: not view.open_operations,
                "the search of the paused Context to end",
            )
    (search,) = _searches(state)
    assert search.outcome is OperationOutcome.SUCCEEDED
    assert service.asked == {"held": 1}


async def test_closing_its_context_ends_a_search_the_service_has_not_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with _SearchService().serving() as service:
        async with _searching_workspace(
            root, monkeypatch, service.port, _HELD, "Started."
        ) as (host, context_id):
            await service.is_reached()
            state = await _code_has_ended(host, context_id)
            archived = await host.http.post(
                f"/api/v1/workspaces/{context_id}:archive",
                params={"wait_for_archived": "true"},
                headers=headers("archive", "archive"),
                json={"expected_revision": state.record.revision},
            )
            assert archived.status_code == 200, archived.text
            closed = await _once(
                host,
                context_id,
                lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
                "the Context to close",
            )
            service.release.set()
    (search,) = _searches(closed)
    assert search.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert _recorded_ends(root, context_id).count(str(search.terminal_message_id)) == 1
    assert service.asked == {"held": 1}


async def test_a_stopped_host_leaves_the_search_unknown_and_asks_nothing_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with _SearchService().serving() as service:
        async with _searching_workspace(
            root, monkeypatch, service.port, _HELD, "Started."
        ) as (host, context_id):
            await service.is_reached()
            await _code_has_ended(host, context_id)
        async with open_lane_host(root) as host:
            state = await _once(
                host,
                context_id,
                lambda view: not view.open_operations,
                "the interrupted search to end",
            )
        service.release.set()
    (search,) = _searches(state)
    assert search.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert _recorded_ends(root, context_id).count(str(search.terminal_message_id)) == 1
    assert service.asked == {"held": 1}


def _killed_around_a_commit(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host before or after the commit that starts or ends the search."""

    side, stage = cut.split(" ")
    port = int((root.parent / "port").read_text())
    commit = aiosqlite.Connection.commit
    wanted = OperationPhase.EXECUTING if stage == "start" else OperationPhase.SETTLED

    async def commit_at_cut(database: aiosqlite.Connection) -> None:
        try:
            rows = await database.execute_fetchall(
                "SELECT body FROM object WHERE kind = 'operation'"
            )
        except sqlite3.OperationalError:
            rows = []
        records = (
            NativeOperationRecord.model_validate_json(unpack_record_payload(row[0]))
            for row in rows
        )
        record = next((item for item in records if item.request.name == _SEARCH), None)
        reached = record is not None and record.phase is wanted
        if reached and side == "before":
            hold_host_at_cut(connection, record.model_dump_json().encode())
        await commit(database)
        if reached:
            hold_host_at_cut(connection, record.model_dump_json().encode())

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            async with _searching_workspace(
                root,
                monkeypatch,
                port,
                code_tool_turn("Search once.", "await web.search('done')"),
                "Searched.",
            ) as (host, context_id):
                await _code_has_ended(host, context_id)
        raise AssertionError(f"The search missed its cut: {cut}")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cut", "asked", "outcome"),
    [
        ("before start", 0, None),
        ("after start", 0, OperationOutcome.OUTCOME_UNKNOWN),
        ("before end", 1, OperationOutcome.OUTCOME_UNKNOWN),
        ("after end", 1, OperationOutcome.SUCCEEDED),
    ],
)
async def test_a_killed_host_never_asks_the_service_again(
    tmp_path: Path, cut: str, asked: int, outcome: OperationOutcome | None
) -> None:
    root = tmp_path / "instance"
    with _SearchService().serving() as service:
        (tmp_path / "port").write_text(str(service.port))
        killed = NativeOperationRecord.model_validate_json(
            await kill_host_at_cut(_killed_around_a_commit, root, cut)
        )
        assert service.asked["done"] == asked
        async with open_lane_host(root) as host:
            state = await _once(
                host,
                str(killed.context_id),
                lambda view: not view.running_code and not view.open_operations,
                "the interrupted search to end",
            )
        found = state.find_operation(killed.operation_id)
        assert (None if found is None else found.outcome) == outcome
        assert service.asked["done"] == asked
