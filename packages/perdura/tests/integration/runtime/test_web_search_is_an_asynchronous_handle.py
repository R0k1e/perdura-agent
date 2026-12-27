"""web.search is an asynchronous Handle operation, through a real CodeRun.

The run is real: a real instance, a real sandbox subprocess and the real
supervision that keeps an Operation alive after its submitting code. Only the backends are fixtures: a
keyed search backend whose HTTP answer the test holds until it releases it, and
the scripted provider endpoint whose hosted-search request the active model's
provider capability issues. The window the behaviour lives in is between code
submitting a search and a backend answering.

Scenarios: SEARCH-HANDLE, SEARCH-ROW-SHAPE, SEARCH-DEFAULT-API,
SEARCH-ONE-ROUTE and SEARCH-SHORT-CIRCUIT.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.search_configuration import configured_search_context
from helpers.tool_sandbox_lane_support import (
    json_object,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.api.http.deps import HostServerState
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.plugins.builtin.web.driver import WebClients
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

_QUERY = "perdura asynchronous search"

_SUBMIT_PROGRAM = code_tool_turn(
    "Starting the search this scenario needs.",
    f"""search_handle = await web.search("{_QUERY}", num_results=2, timeout=60).handle()
submitted_type = type(search_handle).__name__""",
)

_COLLECT_PROGRAM = code_tool_turn(
    "Collecting the search results and reporting them.",
    """envelope = await search_handle
report = {
    "submitted_type": submitted_type,
    "keys": sorted(envelope),
    "query": envelope["query"],
    "rows": [
        [row["rank"], row["url"], row["snippet"]] for row in envelope["results"]
    ],
}
report""",
)


class _KeyedBackend:
    """A keyed search backend whose answer the test holds, then releases."""

    def __init__(self, *, answers: bool) -> None:
        self._answers = answers
        self.requests: list[str] = []
        self.release = anyio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        await self.release.wait()
        if not self._answers:
            return httpx.Response(429, request=request, text="rate limit")
        return httpx.Response(
            200,
            request=request,
            json={
                "results": [
                    {
                        "title": "Keyed first",
                        "url": "https://keyed.example/first",
                        "content": "Keyed first snippet",
                    },
                    {
                        "title": "Keyed second",
                        "url": "https://keyed.example/second",
                    },
                ]
            },
        )


def _a_keyed_backend_is_configured(
    monkeypatch: pytest.MonkeyPatch, backend: _KeyedBackend
) -> None:
    """Answer only external HTTP; configuration and authorization remain real."""

    def search_client(
        self: WebClients, egress: object, endpoint: str
    ) -> httpx.AsyncClient:
        del self, egress, endpoint
        return httpx.AsyncClient(transport=httpx.MockTransport(backend.handle))

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients,
        "get_search",
        search_client,
    )


@pytest.mark.anyio
async def test_a_configured_backend_answers_a_search_that_outlives_its_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEARCH-HANDLE and SEARCH-ROW-SHAPE on a held keyed backend.

    While the keyed backend is held the submitting CodeRun has already reached
    its terminal fact, which an inline search could not
    produce. The provider's hosted search is never asked, because tavily is the
    selected route, and a row the backend gave no snippet for reports `None`.
    """

    backend = _KeyedBackend(answers=True)
    _a_keyed_backend_is_configured(monkeypatch, backend)
    async with _a_started_run(
        tmp_path / "instance",
        monkeypatch,
        search_provider=WebSearchProvider.TAVILY,
        api_key="fixture-tavily-key",
    ) as (
        inference,
        state,
        started,
        observe,
    ):
        await _until(
            lambda: bool(backend.requests),
            what="the keyed backend the CodeRun's search reached",
            state=state,
            started=started,
        )
        submitted = await wait_for_context_state(
            state,
            context_id=started.context_id,
            predicate=lambda snapshot: bool(snapshot.code_run_ends),
            what="the search-submitting CodeRun to settle while its search is held",
        )
        first = submitted.code_run_ends[0]
        assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback

        (operation,) = _handle_operations(await _snapshot(state, started))
        assert operation.phase is OperationPhase.EXECUTING
        assert operation.request.arguments["query"] == _QUERY
        assert operation.context_id == ContextId(started.context_id)
        assert isinstance(operation.origin, CodeRunOperationOrigin)
        assert operation.origin.claim_message_id == first.claim.claim_id
        assert operation.run_id is None

        backend.release.set()
        result, report = await observe()

        assert result.status is RunOutcomeStatus.RETURNED, result.error
        assert report == {
            "submitted_type": "WebSearchHandle",
            "keys": ["query", "results"],
            "query": _QUERY,
            "rows": [
                [1, "https://keyed.example/first", "Keyed first snippet"],
                [2, "https://keyed.example/second", None],
            ],
        }
        assert inference.search_request_count == 0
        (settled,) = _handle_operations(await _snapshot(state, started))
        assert settled.phase is OperationPhase.SETTLED
        assert settled.outcome is OperationOutcome.SUCCEEDED


@pytest.mark.anyio
async def test_the_host_serves_reads_while_search_joins_sdk_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search = builtin_plugin_module("litellm", "search")
    sdk = search.litellm
    loop = asyncio.get_running_loop()
    entered = anyio.Event()
    release = threading.Event()

    class Loading:
        @property
        def aresponses(self) -> object:
            loop.call_soon_threadsafe(entered.set)
            if threading.current_thread() is host_thread:
                raise AssertionError("Search waited for LiteLLM on the Host loop")
            assert release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            return sdk.aresponses

    host_thread = threading.current_thread()
    monkeypatch.setattr(search, "litellm", Loading())
    async with _a_started_run(tmp_path / "instance", monkeypatch) as (
        inference,
        state,
        started,
        observe,
    ):
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
                (pending,) = _handle_operations(await _snapshot(state, started))
                assert pending.outcome is None
                assert inference.search_request_count == 0
        finally:
            release.set()
        result, report = await observe()
        assert result.status is RunOutcomeStatus.RETURNED, result.error
        assert report["query"] == _QUERY
        assert inference.search_request_count == 1


@pytest.mark.anyio
async def test_empty_providers_use_the_active_model_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEARCH-DEFAULT-API: empty providers is the model API only."""

    async with _a_started_run(tmp_path / "instance", monkeypatch) as (
        inference,
        _state,
        _started,
        observe,
    ):
        result, report = await observe()

        assert result.status is RunOutcomeStatus.RETURNED, result.error
        assert report == {
            "submitted_type": "WebSearchHandle",
            "keys": ["query", "results"],
            "query": _QUERY,
            "rows": [[1, "https://search.example/result", None]],
        }
        assert inference.search_request_count == 1


@pytest.mark.anyio
async def test_a_failed_keyed_backend_does_not_fall_through_to_provider_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEARCH-ONE-ROUTE: a selected keyed backend does not fall through."""

    backend = _KeyedBackend(answers=False)
    backend.release.set()
    _a_keyed_backend_is_configured(monkeypatch, backend)
    programs = (_FAILED_ROUTE_PROGRAM, "The selected route failed.")
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        programs,
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                task = "search the web on a failing keyed backend"
                async with configured_search_context(
                    app,
                    inference,
                    provider=WebSearchProvider.TAVILY,
                    api_key="fixture-tavily-key",
                ) as authorize:
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            instructions=task,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"run:{task}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    await authorize(started)
                context_id = SdkContextId(started.context_id)

                result = await wait_for_context_completion(client, context_id)
                assert isinstance(result, Success), result
                observed = result.unwrap()
                report = json_object(observed.output, context=task)

    assert observed.status is RunOutcomeStatus.RETURNED, observed.error
    assert report["got"] is False
    assert len(backend.requests) == 1
    assert inference.search_request_count == 0


_SHORT_CIRCUIT_PROGRAM = code_tool_turn(
    "Starting a search whose keyed backend has no key.",
    f"""try:
    search_handle = await web.search("{_QUERY}", num_results=2, timeout=30).handle()
    report = {{"has_handle": True, "type": type(search_handle).__name__}}
except BaseException as exc:
    report = {{
        "has_handle": False,
        "type": type(exc).__name__,
        "message": str(exc)[:400],
        "code": str(exc.error.code),
        "details": exc.error.details,
    }}
report""",
)

_FAILED_ROUTE_PROGRAM = code_tool_turn(
    "Starting a search whose selected keyed backend fails.",
    f"""try:
    search_handle = web.search("{_QUERY}", num_results=2, timeout=30)
    envelope = await search_handle
    report = {{"got": True, "query": envelope["query"]}}
except BaseException as exc:
    report = {{
        "got": False,
        "type": type(exc).__name__,
        "message": str(exc)[:400],
    }}
report""",
)


@pytest.mark.anyio
async def test_tavily_without_a_key_raises_in_the_submitting_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEARCH-SHORT-CIRCUIT: missing tavily key refuses before a handle exists."""

    backend = _KeyedBackend(answers=True)
    backend.release.set()
    _a_keyed_backend_is_configured(monkeypatch, backend)
    # No WorkItem and no wait: the refused search is one CodeRun.
    programs = (_SHORT_CIRCUIT_PROGRAM, "The key is absent.")
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        programs,
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                task = "search the web without a tavily key"
                async with configured_search_context(
                    app, inference, provider=WebSearchProvider.TAVILY
                ) as authorize:
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            instructions=task,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"run:{task}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    await authorize(started)
                context_id = SdkContextId(started.context_id)

                result = await wait_for_context_completion(client, context_id)
                assert isinstance(result, Success), result
                observed = result.unwrap()
                report = json_object(observed.output, context=task)
                handle_operations = _handle_operations(await _snapshot(state, started))

    assert observed.status is RunOutcomeStatus.RETURNED, observed.error
    assert report["has_handle"] is False
    assert report["code"] == "kernel_operation_refused"
    details = report["details"]
    assert isinstance(details, dict)
    assert details["exception_type"] == "SecretNotBoundError"
    assert backend.requests == []
    assert handle_operations == ()
    assert inference.search_request_count == 0


@asynccontextmanager
async def _a_started_run(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    search_provider: WebSearchProvider | None = None,
    api_key: str | None = None,
) -> AsyncIterator[
    tuple[
        QueuedInferenceServer,
        HostServerState,
        ContextCreated,
        Callable[[], Awaitable[tuple[RunOutcome, JsonObject]]],
    ]
]:
    """Start one scripted run on a model whose provider declares hosted search."""

    programs = (_SUBMIT_PROGRAM, _COLLECT_PROGRAM, "The results are recorded.")
    async with scripted_inference(
        store_root,
        monkeypatch,
        programs,
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                task = "search the web and read the results after the wake"
                async with configured_search_context(
                    app, inference, provider=search_provider, api_key=api_key
                ) as authorize:
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            instructions=task,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=[],
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"run:{task}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    await authorize(started)

                async def observe() -> tuple[RunOutcome, JsonObject]:
                    result = await wait_for_context_completion(
                        client, SdkContextId(started.context_id)
                    )
                    assert isinstance(result, Success), result
                    observed = result.unwrap()
                    return observed, json_object(observed.output, context=task)

                yield inference, state, started, observe


def _handle_operations(snapshot: ContextView) -> tuple[NativeOperationRecord, ...]:
    """The searches that gave a Handle; a refused one is not among them."""

    return tuple(
        operation
        for operation in snapshot.operations
        if operation.request.name == "web.search_start" and operation.returned_handle
    )


async def _snapshot(state: HostServerState, started: ContextCreated) -> ContextView:
    return await view_context(state.services.runtime, ContextId(started.context_id))


async def _until(
    predicate: Callable[[], bool],
    *,
    what: str,
    state: HostServerState,
    started: ContextCreated,
) -> None:
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not predicate():
            await anyio.sleep(0.05)
    assert predicate(), (
        f"never observed: {what}; "
        f"context={describe_context_progress(await _snapshot(state, started))}"
    )
