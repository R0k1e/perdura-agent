"""A failed web search states what its upstream answered, every time.

Real Tasks search through each kind of route and read what ``get()`` raises:
the upstream's status and its own masked error text, with the length cut
left to the mailbox gist fold, the exception type when a transport error
carries no text, and the model's own answer when a hosted search returned
no rows. A refused search does not stop the next one from being sent.

The keyed refusal and the keyed timeouts are two searches of one Run against
one keyed backend, which refuses the first request and times out every later
one.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRefusal,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.search_configuration import configured_search_context
from helpers.tool_sandbox_lane_support import (
    json_object,
    observed_once,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.plugins.builtin.web.driver import WebClients
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextId,
    IdempotencyKey,
)
from pydantic import TypeAdapter
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.web")

_JSON_OBJECT = TypeAdapter(JsonObject)

_KEYED_BACKEND = "keyed-search-backend"

_QUERY = "perdura search failure"
_KEYED_KEY = "fixture-tavily-key-0123456789"  # pragma: allowlist secret
_KEYED_UPSTREAM_MESSAGE = f"key {_KEYED_KEY} may not run this query. " + "x" * 5_000

_READ = """try:
    envelope = await search_handle
    outcomes.append({"keys": sorted(envelope), "rows": len(envelope["results"])})
except Exception as exc:
    outcomes.append(
        {
            "raised": type(exc).__name__,
            "code": str(exc.error.code),
            "details": exc.error.details,
        }
    )
"""
_SEARCH = f"""search_handle = await web.search(
    "{_QUERY}", num_results=2, timeout=60
).handle()
await suspend()"""


def _searches(count: int) -> tuple[ExecutePythonTurn, ...]:
    """`count` searches, each submitted in one Step and read in the next.

    The last read writes every outcome as the Run's report.
    """

    first = execute_python_turn("Starting a search.", "outcomes = []\n" + _SEARCH)
    between = execute_python_turn("Reading it and searching again.", _READ + _SEARCH)
    last = execute_python_turn(
        "Reading the last search and reporting what was read.",
        _READ + 'report = {"outcomes": outcomes}\n' + written_report_return(),
    )
    return (first, *(between,) * (count - 1), last)


async def _outcomes(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: Sequence[ExecutePythonTurn],
    *,
    provider: str,
    model_name: str,
    refusals: Sequence[ProviderRefusal] = (),
    search_provider: WebSearchProvider | None = None,
    search_key: str | None = None,
) -> tuple[list[JsonObject], QueuedInferenceServer]:
    async with scripted_inference(
        store_root,
        monkeypatch,
        programs,
        provider=provider,
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name=model_name,
    ) as inference:
        inference.search_refusals.extend(refusals)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                task = "search the web and read each outcome"
                async with configured_search_context(
                    app, inference, provider=search_provider, api_key=search_key
                ) as authorize:
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            goal=task,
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
                context_id = ContextId(started.context_id)
                result = await wait_for_context_completion(client, context_id)
                assert isinstance(result, Success), result
                observed = result.unwrap()
                assert observed.execution_status is ContextExecutionStatus.IDLE, (
                    observed.execution_error
                )
                report = await read_written_json_object(
                    store_root, context_id, context="search outcomes"
                )
    outcomes = report["outcomes"]
    assert isinstance(outcomes, list), report
    return [_JSON_OBJECT.validate_python(outcome) for outcome in outcomes], (inference)


def _a_keyed_backend_answers(
    monkeypatch: pytest.MonkeyPatch,
    handler: httpx.MockTransport,
) -> None:
    def search_client(
        self: WebClients, egress: object, endpoint: str
    ) -> httpx.AsyncClient:
        del self, egress, endpoint
        return httpx.AsyncClient(transport=handler)

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients,
        "get_search",
        search_client,
    )


def _failure(outcome: dict[str, object]) -> JsonObject:
    assert outcome.get("raised") == "OperationFailed", outcome
    assert outcome["code"] == "web_search_failed"
    details = outcome["details"]
    assert isinstance(details, dict)
    return _JSON_OBJECT.validate_python(details)


async def _keyed_backend_searches(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """One refused search, then one the backend times out until it gives up."""
    root.mkdir(parents=True, exist_ok=True)
    requests: list[str] = []

    def refuse_then_time_out(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) > 1:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(
            400,
            request=request,
            headers={"Set-Cookie": "session=upstream-cookie-value"},
            json={"error": {"message": _KEYED_UPSTREAM_MESSAGE, "code": "bad_query"}},
        )

    _a_keyed_backend_answers(monkeypatch, httpx.MockTransport(refuse_then_time_out))
    outcomes, inference = await _outcomes(
        root / "instance",
        monkeypatch,
        _searches(2),
        provider="responses",
        model_name="gpt-5.4",
        search_provider=WebSearchProvider.TAVILY,
        search_key=_KEYED_KEY,
    )
    refused, timed_out = outcomes
    return json_object(
        {
            "refused": refused,
            "timed_out": timed_out,
            "backend_requests": len(requests),
            "hosted_search_requests": inference.search_request_count,
        },
        context="search backend observations",
    )


async def _keyed_backend(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        _KEYED_BACKEND,
        lambda attempt_root: _keyed_backend_searches(attempt_root, monkeypatch),
    )


@pytest.mark.anyio
@pytest.mark.xdist_group(_KEYED_BACKEND)
async def test_a_refused_keyed_search_states_the_upstreams_own_error(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _keyed_backend(module_temp_root, monkeypatch)
    outcome = observation["refused"]
    assert isinstance(outcome, dict)

    details = _failure(dict(outcome))
    assert details["status_code"] == 400
    assert details["provider"] == WebSearchProvider.TAVILY.value
    stated = details["upstream_error"]
    assert isinstance(stated, dict)
    assert stated["code"] == "bad_query"
    masked = _KEYED_UPSTREAM_MESSAGE.replace(_KEYED_KEY, CREDENTIAL_MASK)
    assert stated["message"] == masked
    assert len(masked) > 2_000
    # The refusal took the backend's first request alone; the timed-out
    # search took the three after it.
    timed_out = observation["timed_out"]
    assert isinstance(timed_out, dict)
    attempts = _failure(dict(timed_out))["attempts"]
    assert isinstance(attempts, int)
    assert observation["backend_requests"] == 1 + attempts
    assert observation["hosted_search_requests"] == 0


@pytest.mark.anyio
@pytest.mark.xdist_group(_KEYED_BACKEND)
async def test_a_search_exhausted_by_timeouts_names_the_exception_type(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _keyed_backend(module_temp_root, monkeypatch)
    outcome = observation["timed_out"]
    assert isinstance(outcome, dict)

    details = _failure(dict(outcome))
    assert details["attempts"] == 3
    assert observation["backend_requests"] == 1 + 3
    stated = details["upstream_error"]
    assert isinstance(stated, dict)
    assert stated["message"] == httpx.ReadTimeout.__name__


@pytest.mark.anyio
async def test_a_refused_search_does_not_stop_the_next_from_being_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_message = "web_search is not enabled for this key"
    refusal = ProviderRefusal(
        status=400,
        body={"error": {"message": upstream_message, "code": "tool_not_enabled"}},
    )
    # A Responses route asks once more without its include entry, so each
    # refused search is two refused requests.
    outcomes, inference = await _outcomes(
        tmp_path / "instance",
        monkeypatch,
        _searches(3),
        provider="responses",
        model_name="gpt-5.4",
        refusals=(refusal,) * 4,
    )

    first, second, third = outcomes
    for refused in (first, second):
        details = _failure(refused)
        assert details["status_code"] == refusal.status
        stated = details["upstream_error"]
        assert isinstance(stated, dict)
        assert upstream_message in str(stated["message"])
    assert third == {"keys": ["query", "results"], "rows": 1}
    assert inference.search_request_count == 5


@pytest.mark.anyio
async def test_a_search_with_no_rows_states_the_models_own_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fixture answers a Chat Completions hosted search with text and no
    # citation, which is how a deployment that does not search answers.
    outcomes, inference = await _outcomes(
        tmp_path / "instance",
        monkeypatch,
        _searches(1),
        provider="openai",
        model_name="gpt-4o-search-preview",
    )

    (outcome,) = outcomes
    details = _failure(outcome)
    assert details.get("answer_text") == "no search performed", sorted(details)
    assert inference.search_request_count == 1
