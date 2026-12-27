"""web.search authority checks before reading its key, and survival past code end.

Every test runs a real Host and real sandbox CodeRuns against a mocked HTTP
transport for the keyed search provider. A gate on the public
``WebSearchDriver.run`` boundary pauses after the search has started and before
it reads its key, so authority and lifecycle changes happen deterministically
in that window.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.search_configuration import configure_search
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.plugin.web_search_configuration import web_search_api_key_env
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId, OperationId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

pytestmark = pytest.mark.anyio

_QUERY = "perdura search authority pin"
_SEARCH_NAMES = frozenset({"web.search", "web.search_start"})
_TAVILY_FIXTURE = "fixture-tavily-key"  # pragma: allowlist secret
_BRAVE_FIXTURE = "fixture-brave-key"  # pragma: allowlist secret
_TAVILY_REPLACEMENT = "replacement-tavily-key"  # pragma: allowlist secret


class _HeldSearchBackend:
    """Mock search HTTP endpoint that records requests and optionally holds."""

    def __init__(self, *, hold: bool = False) -> None:
        self._hold = hold
        self.requests: list[str] = []
        self.reached = anyio.Event()
        self.release = anyio.Event()
        if not hold:
            self.release.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        self.reached.set()
        if self._hold:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await self.release.wait()
        return httpx.Response(
            200,
            request=request,
            json={
                "results": [
                    {
                        "title": "Pinned result",
                        "url": "https://search.example/pinned",
                        "content": "Pinned snippet",
                    }
                ]
            },
        )


@dataclass
class _BeforeKeyGate:
    entered: anyio.Event = field(default_factory=anyio.Event)
    release: anyio.Event = field(default_factory=anyio.Event)
    finished: anyio.Event = field(default_factory=anyio.Event)
    fired: bool = False


def _install_search_backend(
    monkeypatch: pytest.MonkeyPatch, backend: _HeldSearchBackend
) -> None:
    def search_client(self: object, egress: object, endpoint: str) -> httpx.AsyncClient:
        del self, egress, endpoint
        return httpx.AsyncClient(transport=httpx.MockTransport(backend.handle))

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients,
        "get_search",
        search_client,
    )


@asynccontextmanager
async def _pause_before_key_read(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_BeforeKeyGate]:
    gate = _BeforeKeyGate()
    driver_cls = builtin_plugin_module("tool-web", "driver").WebSearchDriver
    original_run = driver_cls.run

    async def gated_run(self: object, prepared: object, *, deadline: object) -> object:
        if not gate.fired:
            gate.fired = True
            gate.entered.set()
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await gate.release.wait()
                return await original_run(self, prepared, deadline=deadline)
            finally:
                gate.finished.set()
        return await original_run(self, prepared, deadline=deadline)

    monkeypatch.setattr(driver_cls, "run", gated_run)
    try:
        yield gate
    finally:
        gate.release.set()


async def _wait_state(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _wait_settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[ContextView, CodeRunSettlement]:
    state = await _wait_state(
        host,
        context_id,
        lambda current: len(current.code_run_ends) >= count
        and not current.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        f"CodeRun {count} to settle",
    )
    return state, state.code_run_ends[count - 1]


async def _create_workspace(host: LaneHost, instructions: str, key: str) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        headers=headers(key, key),
        json={
            "instructions": instructions,
            "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _personal_context_id(host: LaneHost) -> str:
    response = await host.http.get("/ui-api/v1/personal-context")
    assert response.status_code == 200, response.text
    return str(response.json()["context_id"])


def _executing_search_id(state: ContextView) -> OperationId:
    matches = [
        op.operation_id
        for op in state.operations
        if str(op.request.name) in _SEARCH_NAMES
        and op.phase is OperationPhase.EXECUTING
    ]
    assert len(matches) == 1, matches
    return matches[0]


async def _send_operator_message(
    host: LaneHost, context_id: str, text: str, key: str
) -> None:
    response = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages",
        headers=headers(key, key),
        json={"message": text},
    )
    assert response.status_code == 200, response.text


_START_SEARCH_CODE = (
    f"search_handle = await web.search({_QUERY!r}, num_results=1, timeout=60).handle()\n"
    "type(search_handle).__name__"
)


@pytest.mark.parametrize("replacement", (None, WebSearchProvider.BRAVE))
async def test_search_refuses_when_service_changes_before_key_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: WebSearchProvider | None,
) -> None:
    root = tmp_path / "search-service-changed"
    backend = _HeldSearchBackend()
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Start search.", _START_SEARCH_CODE), "Started."),
        ),
        open_lane_host(root) as host,
        _pause_before_key_read(monkeypatch) as gate,
    ):
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search the web.", "srv-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.entered.wait()
        state, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
        search_op_id = _executing_search_id(state)

        personal_id = await _personal_context_id(host)
        if replacement is not None:
            # Usable, so a new search would run: the admitted one still must not.
            settings = await host.http.get(
                f"/ui-api/v1/contexts/{personal_id}/settings"
            )
            assert settings.status_code == 200, settings.text
            bound = await host.http.patch(
                f"/ui-api/v1/contexts/{personal_id}/secrets/"
                f"{web_search_api_key_env(replacement)}",
                json={
                    "expected_revision": settings.json()["revision"],
                    "decision": SecretLocalDecision.BIND.value,
                    "value": _BRAVE_FIXTURE,
                },
                headers={"Idempotency-Key": "bind-replacement-service"},
            )
            assert bound.status_code == 200, bound.text
        config_path = f"/ui-api/v1/contexts/{personal_id}/plugins/tool-web/config"
        current = await host.http.get(config_path)
        assert current.status_code == 200, current.text
        changed = await host.http.patch(
            config_path,
            json={
                "expected_revision": current.json()["revision"],
                "values": {
                    "providers": [] if replacement is None else [replacement.value]
                },
                "removals": [],
            },
            headers={"Idempotency-Key": "change-search-service"},
        )
        assert changed.status_code == 200, changed.text
        gate.release.set()

        settled = await _wait_state(
            host,
            context_id,
            lambda view: view.operation(search_op_id).phase is OperationPhase.SETTLED,
            "search to settle after service change",
        )
        assert settled.operation(search_op_id).outcome is OperationOutcome.FAILED
        assert backend.requests == []


async def test_search_refuses_when_secret_is_recreated_before_key_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "search-secret-changed"
    backend = _HeldSearchBackend()
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Start search.", _START_SEARCH_CODE), "Started."),
        ),
        open_lane_host(root) as host,
        _pause_before_key_read(monkeypatch) as gate,
    ):
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search the web.", "sec-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.entered.wait()
        state, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
        search_op_id = _executing_search_id(state)

        personal_id = await _personal_context_id(host)
        secret_key = web_search_api_key_env(WebSearchProvider.TAVILY)
        settings_path = f"/ui-api/v1/contexts/{personal_id}/settings"
        secret_path = f"/ui-api/v1/contexts/{personal_id}/secrets/{secret_key}"

        settings = await host.http.get(settings_path)
        assert settings.status_code == 200, settings.text
        disabled = await host.http.patch(
            secret_path,
            json={
                "expected_revision": settings.json()["revision"],
                "decision": SecretLocalDecision.DISABLE.value,
            },
            headers={"Idempotency-Key": "disable-search-secret"},
        )
        assert disabled.status_code == 200, disabled.text

        rebound = await host.http.patch(
            secret_path,
            json={
                "expected_revision": disabled.json()["revision"],
                "decision": SecretLocalDecision.BIND.value,
                "value": _TAVILY_REPLACEMENT,
            },
            headers={"Idempotency-Key": "rebind-search-secret"},
        )
        assert rebound.status_code == 200, rebound.text
        gate.release.set()

        settled = await _wait_state(
            host,
            context_id,
            lambda view: view.operation(search_op_id).phase is OperationPhase.SETTLED,
            "search to settle after secret recreation",
        )
        assert settled.operation(search_op_id).outcome is OperationOutcome.FAILED
        assert backend.requests == []


async def test_search_continues_when_context_is_paused_before_key_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "search-context-paused"
    backend = _HeldSearchBackend()
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Start search.", _START_SEARCH_CODE), "Started."),
        ),
        open_lane_host(root) as host,
        _pause_before_key_read(monkeypatch) as gate,
    ):
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search the web.", "pause-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.entered.wait()
        state, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
        search_op_id = _executing_search_id(state)

        paused = await host.sdk.contexts.pause(
            SdkContextId(context_id),
            PublicContextControlRequest(
                expected_revision=state.record.control_revision
            ),
            idempotency_key=IdempotencyKey("pause-before-search-key"),
        )
        assert isinstance(paused, Success), paused
        gate.release.set()

        settled = await _wait_state(
            host,
            context_id,
            lambda view: view.operation(search_op_id).phase is OperationPhase.SETTLED,
            "search to succeed while Context is paused",
        )
        assert settled.operation(search_op_id).outcome is OperationOutcome.SUCCEEDED
        assert len(backend.requests) == 1


async def test_search_stops_when_context_is_closed_before_key_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "search-context-closed"
    backend = _HeldSearchBackend()
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (code_tool_turn("Start search.", _START_SEARCH_CODE), "Started."),
        ),
        open_lane_host(root) as host,
        _pause_before_key_read(monkeypatch) as gate,
    ):
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search the web.", "close-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.entered.wait()
        state, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
        search_op_id = _executing_search_id(state)

        archived = await host.http.post(
            f"/api/v1/workspaces/{context_id}:archive",
            params={"wait_for_archived": "true"},
            headers=headers("archive-before-key", "archive-before-key"),
            json={"expected_revision": state.record.revision},
        )
        assert archived.status_code == 200, archived.text
        gate.release.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gate.finished.wait()

        closed = await _wait_state(
            host,
            context_id,
            lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
            "archived Context to be closed",
        )
        assert backend.requests == []
        assert closed.operation(search_op_id).outcome is not OperationOutcome.SUCCEEDED


async def test_search_runs_on_after_its_code_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "search-code-cancelled"
    backend = _HeldSearchBackend(hold=True)
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn(
                    "Start search and wait.",
                    f"search_handle = await web.search({_QUERY!r}, num_results=1, timeout=60).handle()\n"
                    "await me.dashboard.send('Search started')\n"
                    "await search_handle",
                ),
                *("Noted.",) * 4,
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        # The end of the search may wake an inference before the message comes,
        # or be read by the one that answers it.
        inference.answer_when(
            "Read the finished search",
            code_tool_turn(
                "Read search handle after cancellation.",
                "envelope = await search_handle\n"
                "(envelope['query'], envelope['results'][0]['url'])",
            ),
        )
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search and wait.", "cancel-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await backend.reached.wait()
        waiting = await _wait_state(
            host,
            context_id,
            lambda view: any(
                isinstance(msg.content, TextMessageContent)
                and msg.content.text == "Search started"
                for msg in view.messages
            ),
            "code to report search started",
        )
        search_op_id = _executing_search_id(waiting)
        cancelled = await host.sdk.contexts.cancel(
            SdkContextId(context_id),
            PublicContextControlRequest(
                expected_revision=waiting.record.control_revision
            ),
            idempotency_key=IdempotencyKey("cancel-waiting-code"),
        )
        assert isinstance(cancelled, Success), cancelled
        _, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.CANCELLED

        backend.release.set()
        settled = await _wait_state(
            host,
            context_id,
            lambda view: view.operation(search_op_id).phase is OperationPhase.SETTLED,
            "search to succeed after submitting code was cancelled",
        )
        assert settled.operation(search_op_id).outcome is OperationOutcome.SUCCEEDED
        assert len(backend.requests) == 1

        await _send_operator_message(
            host, context_id, "Read the finished search", "read-after-cancel"
        )
        _, second = await _wait_settled(host, context_id, 2)
        assert second.outcome is CodeRunOutcome.SUCCEEDED, second.traceback
        assert second.value_excerpt == f"({_QUERY!r}, 'https://search.example/pinned')"


async def test_search_runs_on_after_its_code_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "search-code-failed"
    backend = _HeldSearchBackend(hold=True)
    _install_search_backend(monkeypatch, backend)
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                code_tool_turn(
                    "Start search then fail.",
                    f"search_handle = await web.search({_QUERY!r}, num_results=1, timeout=60).handle()\n"
                    "raise ValueError('submitting code failed')",
                ),
                *("Noted.",) * 4,
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        # The end of the search may wake an inference before the message comes,
        # or be read by the one that answers it.
        inference.answer_when(
            "Read the finished search",
            code_tool_turn(
                "Read search handle after failure.",
                "envelope = await search_handle\n"
                "(envelope['query'], envelope['results'][0]['url'])",
            ),
        )
        await configure_search(
            host.app, provider=WebSearchProvider.TAVILY, api_key=_TAVILY_FIXTURE
        )
        context_id = await _create_workspace(host, "Search then fail.", "fail-ws")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await backend.reached.wait()
        after_fail, first = await _wait_settled(host, context_id, 1)
        assert first.outcome is CodeRunOutcome.FAILED
        search_op_id = _executing_search_id(after_fail)

        backend.release.set()
        settled = await _wait_state(
            host,
            context_id,
            lambda view: view.operation(search_op_id).phase is OperationPhase.SETTLED,
            "search to succeed after submitting code failed",
        )
        assert settled.operation(search_op_id).outcome is OperationOutcome.SUCCEEDED
        assert len(backend.requests) == 1

        await _send_operator_message(
            host, context_id, "Read the finished search", "read-after-fail"
        )
        _, second = await _wait_settled(host, context_id, 2)
        assert second.outcome is CodeRunOutcome.SUCCEEDED, second.traceback
        assert second.value_excerpt == f"({_QUERY!r}, 'https://search.example/pinned')"
