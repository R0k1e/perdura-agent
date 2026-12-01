"""Behavior tests for web.search's one selected route.

The success path returns the selected backend's ranked rows, and a keyed
failure does not call the provider executor.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from helpers.network_egress import (
    TransportBackedEgress,
    configured_transport_egress,
)
from helpers.web_search import (
    PreparedProviderSearchFixture,
    PreparedSearchFixture,
    RecordingSearchPermissions,
    SearchHandleFailure,
    search_envelope,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderModelConfig,
    ProviderModelMetadata,
    WireProtocol,
)
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchExecutor,
    ProviderSearchRequest,
    ProviderSearchRow,
    SearchStreamState,
    WebSearchProvider,
    collect_responses_web_search_event,
    rows_or_empty_error,
    search_status_error,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.plugin.upstream_error import UpstreamErrorText
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsPatch,
    WebSearchSettingsView,
)
from perdura.abi.tool.handle_ready import HandleOperationSubmission, WebSearchIdentity
from perdura.plugins.builtin.web.arg_types import WebSearchArgs
from perdura.plugins.builtin.web.defaults import default_web_search_settings
from perdura.plugins.builtin.web.driver import (
    PreparedWebSearch,
    SearchProviderConfig,
    WebClients,
    WebSearchDriver,
    WebSearchHandle,
    WebSearchItem,
    WebSearchProviderError,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OperationId,
    RunId,
)

_TAVILY_ROW = WebSearchItem(
    rank=1,
    title="Primary",
    url="https://example.com/primary",
    snippet="Primary snippet",
)


def _ctx(egress: TransportBackedEgress | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        active_model_metadata=None,
        run_owned_operations=PreparedSearchFixture(
            WebSearchProvider.TAVILY, "test-tavily-key"
        ),
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        network_egress=egress
        or TransportBackedEgress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )


def _selected_model(
    *,
    model_name: str,
    provider: str,
    api_base: str | None = None,
    args: dict[str, object] | None = None,
) -> SelectedProviderModelMetadata:
    return SelectedProviderModelMetadata(
        model_id="fixture-selected-model",
        definition_message_id=MessageId("fixture-selected-model-defined"),
        owner=IMProfileOwner.instance(),
        configuration=ProviderModelMetadata(
            model_name=model_name, provider=provider, api_base=api_base, args=args or {}
        ),
    )


async def _host_provider_search(
    driver: WebSearchDriver,
    executor: ProviderSearchExecutor,
    configuration: ProviderModelConfig,
) -> dict[str, object]:
    del driver
    results = await _run_route(
        MagicMock(),
        "docs",
        2,
        SearchProviderConfig(
            provider=WebSearchProvider.PROVIDER,
            executor=executor,
            model_config=configuration,
        ),
        configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
        operation_deadline=LocalDeadline(asyncio.get_running_loop().time() + 30),
    )
    return {
        "query": "docs",
        "results": [item.model_dump(mode="json") for item in results],
    }


def _provider_config(provider: WebSearchProvider) -> SearchProviderConfig:
    return SearchProviderConfig(provider=provider, api_key=f"{provider.value}-key")


def _stub_search_provider(monkeypatch, outcomes):
    return _counting_search_provider(
        monkeypatch,
        {
            provider: lambda _attempt, outcome=outcome: outcome
            for provider, outcome in outcomes.items()
        },
    )


def _counting_search_provider(monkeypatch, handlers):
    calls = []

    def answer(request):
        provider = next(
            provider for provider in handlers if provider.value in request.url.host
        )
        calls.append(provider)
        outcome = handlers[provider](calls.count(provider))
        if isinstance(outcome, WebSearchProviderError):
            return httpx.Response(
                outcome.status_code, json={"error": str(outcome)}, request=request
            )
        if isinstance(outcome, BaseException):
            raise outcome
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": row.title, "url": row.url, "content": row.snippet}
                    for row in outcome
                ]
            },
            request=request,
        )

    monkeypatch.setattr(
        WebClients,
        "get_search",
        lambda self, egress, endpoint: httpx.AsyncClient(
            transport=httpx.MockTransport(answer)
        ),
    )
    return calls


async def _run_route(clients, query, num, config, egress, *, operation_deadline=None):
    driver = WebSearchDriver(host_egress=egress)
    prepared = PreparedWebSearch(
        query=query,
        num_results=num,
        provider=config,
        host_admission=PreparedSearchFixture(
            WebSearchProvider.TAVILY, "fixture-key"
        ).host_admission,
    )
    try:
        result = await driver.run(
            prepared,
            deadline=operation_deadline
            or LocalDeadline(asyncio.get_running_loop().time() + 30),
        )
        return tuple(result.results)
    finally:
        await driver.shutdown()


def test_default_web_search_settings_select_the_api_route() -> None:
    assert default_web_search_settings().providers == ()


def test_a_patch_with_two_providers_is_invalid() -> None:
    with pytest.raises(ValueError, match="at most one API-key backend"):
        WebSearchSettingsPatch.model_validate({"providers": ["tavily", "brave"]})


@pytest.mark.asyncio
async def test_selected_backend_success_returns_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_search_provider(
        monkeypatch,
        {WebSearchProvider.TAVILY: [_TAVILY_ROW]},
    )

    result = await _run_route(
        MagicMock(),
        "docs",
        2,
        _provider_config(WebSearchProvider.TAVILY),
        _ctx().network_egress,
    )

    assert result == (_TAVILY_ROW,)


@pytest.mark.asyncio
async def test_network_error_retries_same_provider_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _counting_search_provider(
        monkeypatch,
        {
            WebSearchProvider.TAVILY: lambda attempt: (
                httpx.RemoteProtocolError("peer closed connection")
                if attempt < 3
                else [_TAVILY_ROW]
            ),
        },
    )

    result = await _run_route(
        MagicMock(),
        "docs",
        2,
        _provider_config(WebSearchProvider.TAVILY),
        _ctx().network_egress,
    )

    assert result == (_TAVILY_ROW,)


@pytest.mark.asyncio
async def test_network_error_retries_three_times_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _counting_search_provider(
        monkeypatch,
        {
            WebSearchProvider.TAVILY: lambda _attempt: httpx.RemoteProtocolError(
                "peer closed connection"
            ),
        },
    )

    with pytest.raises(WebSearchProviderError) as exc_info:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            _provider_config(WebSearchProvider.TAVILY),
            _ctx().network_egress,
        )

    assert exc_info.value.retryable is True
    assert exc_info.value.provider is WebSearchProvider.TAVILY


@pytest.mark.asyncio
async def test_timeout_retries_same_provider_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _counting_search_provider(
        monkeypatch,
        {
            WebSearchProvider.TAVILY: lambda _attempt: httpx.TimeoutException(
                "timed out"
            ),
        },
    )

    with pytest.raises(WebSearchProviderError) as exc_info:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            _provider_config(WebSearchProvider.TAVILY),
            _ctx().network_egress,
        )

    assert exc_info.value.provider is WebSearchProvider.TAVILY
    assert exc_info.value.attempts == len(calls)


@pytest.mark.asyncio
async def test_an_exhausted_timeout_with_no_text_names_its_exception_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _counting_search_provider(
        monkeypatch,
        {WebSearchProvider.TAVILY: lambda _attempt: httpx.ReadTimeout("")},
    )

    with pytest.raises(WebSearchProviderError) as exc_info:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            _provider_config(WebSearchProvider.TAVILY),
            _ctx().network_egress,
        )

    assert exc_info.value.upstream_error is not None
    assert exc_info.value.upstream_error.message == httpx.ReadTimeout.__name__


@pytest.mark.asyncio
async def test_retryable_provider_error_fails_after_one_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _counting_search_provider(
        monkeypatch,
        {
            WebSearchProvider.TAVILY: lambda _attempt: WebSearchProviderError(
                provider=WebSearchProvider.TAVILY,
                message="web.search: tavily rate limited",
                retryable=True,
                status_code=429,
            ),
        },
    )

    with pytest.raises(WebSearchProviderError) as exc_info:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            _provider_config(WebSearchProvider.TAVILY),
            _ctx().network_egress,
        )

    assert exc_info.value.provider is WebSearchProvider.TAVILY
    assert exc_info.value.status_code == 429


def _tavily_success_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "results": [
                    {
                        "title": "Primary",
                        "url": "https://example.com/primary",
                        "content": "Primary snippet",
                    }
                ]
            },
        )

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_web_search_op_returns_primary_provenance() -> None:
    transport = _tavily_success_transport()
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.TAVILY,)),
        host_egress=configured_transport_egress(transport),
    )
    result = await search_envelope(
        driver,
        {"query": "docs", "num_results": 2},
        _ctx(TransportBackedEgress(transport)),
    )

    assert set(result) == {"query", "results"}
    assert result["query"] == "docs"
    assert result["results"][0]["url"] == "https://example.com/primary"


@pytest.mark.asyncio
async def test_web_search_preserves_metadata_route_and_private_host_model_execution(
    tmp_path: Path,
) -> None:
    requests: list[ProviderSearchRequest] = []
    auth_file = tmp_path / "selected-auth.json"
    auth_file.write_text('{"fixture": "temporary"}')

    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        return (
            ProviderSearchRow(title="Provider result", url="https://provider.example"),
        )

    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=()),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )
    ctx = SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        network_egress=TransportBackedEgress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
        active_model_metadata=_selected_model(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
            args={"auth_file": f" {auth_file} "},
        ),
    )
    ctx.run_owned_operations = PreparedProviderSearchFixture(
        ctx.active_model_metadata, provider_search
    )
    admitted = await search_envelope(driver, {"query": "docs", "num_results": 2}, ctx)
    assert admitted["results"][0]["url"] == "https://provider.example"
    assert requests[0].model == "gpt-5.4"
    assert requests[0].api_base == "https://search.example/v1"
    assert requests[0].api_key is None
    assert requests[0].auth_file is None
    result = await _host_provider_search(
        driver,
        provider_search,
        ProviderModelConfig(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
            api_key="global-placeholder",
            args={"auth_file": f" {auth_file} "},
        ),
    )

    assert set(result) == {"query", "results"}
    assert result["results"] == [
        {
            "rank": 1,
            "title": "Provider result",
            "url": "https://provider.example",
            "snippet": None,
        }
    ]
    request = requests[-1]
    assert request.model == "gpt-5.4"
    assert request.api_base == "https://search.example/v1"
    assert request.api_key == "global-placeholder"  # pragma: allowlist secret
    assert request.auth_file == auth_file


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_failure", (False, True))
async def test_prepared_route_retains_masked_failure_retry_classification(
    transport_failure: bool,
) -> None:
    used_key = "web_search_failed"
    requests: list[ProviderSearchRequest] = []

    async def refused(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        error = (
            httpx.ReadTimeout(f"upstream {used_key}")
            if transport_failure
            else ProviderSearchError(
                f"refused {used_key}",
                retryable=False,
                status_code=403,
                upstream_error=UpstreamErrorText(
                    message=f"upstream {used_key}", status=403
                ),
                answer_text=f"answer {used_key}",
            )
        )
        raise SecretMaskedError(error, secret_mask((used_key,)))

    selected = _selected_model(model_name="gpt-5.4", provider="responses")
    fixture = PreparedProviderSearchFixture(selected, refused)
    egress = configured_transport_egress(
        httpx.MockTransport(lambda request: httpx.Response(500, request=request))
    )
    port = await fixture.prepare_provider_search(selected, egress)
    operation_id = OperationId("fixture-direct-route-search")
    await fixture.submit_search_handle(
        HandleOperationSubmission(
            operation_id=operation_id,
            identity=WebSearchIdentity(search_id="fixture-route", query="docs"),
            operation="web.search",
            timeout_seconds=30,
        ),
        port.host_admission,
    )
    with pytest.raises(WebSearchProviderError) as caught:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            SearchProviderConfig(
                provider=WebSearchProvider.PROVIDER,
                prepared_port=port.bind(operation_id),
            ),
            egress,
            operation_deadline=LocalDeadline(asyncio.get_running_loop().time() + 30),
        )
    failure = caught.value
    assert failure.provider is WebSearchProvider.PROVIDER
    assert failure.retryable is transport_failure
    assert failure.status_code == (None if transport_failure else 403)
    assert failure.attempts == (3 if transport_failure else 1)
    assert len(requests) == failure.attempts
    assert used_key not in str(failure)
    assert failure.upstream_error is not None
    assert used_key not in failure.upstream_error.message
    if not transport_failure:
        assert failure.answer_text is not None
        assert used_key not in failure.answer_text


@pytest.mark.asyncio
async def test_configured_backend_is_asked_and_the_provider_route_is_not() -> None:
    requests: list[ProviderSearchRequest] = []

    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        return (
            ProviderSearchRow(title="Provider result", url="https://provider.example"),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Configured result",
                            "url": "https://configured.example",
                            "description": "Configured snippet",
                        }
                    ]
                }
            },
        )

    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.BRAVE,)),
        host_egress=configured_transport_egress(httpx.MockTransport(handler)),
    )
    ctx = SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        run_owned_operations=PreparedSearchFixture(
            WebSearchProvider.BRAVE, "configured-key"
        ),
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        network_egress=TransportBackedEgress(httpx.MockTransport(handler)),
        active_model_metadata=_selected_model(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
        ),
    )
    ctx.run_owned_operations.provider_fixture = PreparedProviderSearchFixture(
        ctx.active_model_metadata, provider_search
    )
    result = await search_envelope(driver, {"query": "docs", "num_results": 2}, ctx)

    assert result["results"][0]["url"] == "https://configured.example"
    assert requests == []


@pytest.mark.asyncio
async def test_keyed_network_retries_do_not_call_a_present_provider_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[ProviderSearchRequest] = []

    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        return (
            ProviderSearchRow(title="Provider result", url="https://provider.example"),
        )

    _counting_search_provider(
        monkeypatch,
        {
            WebSearchProvider.TAVILY: lambda _attempt: httpx.TimeoutException(
                "timed out"
            ),
        },
    )
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.TAVILY,)),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )

    ctx = _ctx()
    ctx.active_model_metadata = _selected_model(
        model_name="gpt-5.4", provider="responses"
    )
    ctx.run_owned_operations.provider_fixture = PreparedProviderSearchFixture(
        ctx.active_model_metadata, provider_search
    )
    with pytest.raises(SearchHandleFailure):
        await search_envelope(driver, {"query": "docs", "num_results": 2}, ctx)

    assert requests == []


@pytest.mark.asyncio
async def test_a_failed_keyed_backend_does_not_fall_through_to_the_provider_route() -> (
    None
):
    requests: list[ProviderSearchRequest] = []

    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        return (
            ProviderSearchRow(title="Provider result", url="https://provider.example"),
        )

    rate_limited = httpx.MockTransport(
        lambda request: httpx.Response(429, request=request, text="rate limit")
    )

    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.BRAVE,)),
        host_egress=configured_transport_egress(rate_limited),
    )
    ctx = SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        run_owned_operations=PreparedSearchFixture(
            WebSearchProvider.BRAVE, "configured-key"
        ),
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        network_egress=TransportBackedEgress(rate_limited),
        active_model_metadata=_selected_model(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
        ),
    )
    ctx.run_owned_operations.provider_fixture = PreparedProviderSearchFixture(
        ctx.active_model_metadata, provider_search
    )
    with pytest.raises(SearchHandleFailure):
        await search_envelope(driver, {"query": "docs", "num_results": 2}, ctx)

    assert requests == []


def test_prepare_refuses_a_model_capability_without_declared_search() -> None:
    capability = ProviderCapability(
        provider_name="openai", wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS
    )
    with pytest.raises(ValueError):
        capability.prepare_search_route(
            ProviderModelMetadata(model_name="gpt-5.4", provider="openai")
        )


@pytest.mark.asyncio
async def test_prepare_refuses_a_selected_backend_whose_key_is_empty() -> None:
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.TAVILY,)),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )
    ctx = SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        run_owned_operations=PreparedSearchFixture(WebSearchProvider.TAVILY, ""),
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        active_model_metadata=_selected_model(
            model_name="gpt-5.4",
            provider="responses",
        ),
    )

    with pytest.raises(SearchHandleFailure) as caught:
        await search_envelope(driver, {"query": "docs"}, ctx)
    assert str(caught.value.completion.error.code) == "web_search_failed"


@pytest.mark.asyncio
async def test_a_citation_free_declared_route_fails_as_that_route() -> None:
    async def provider_search(
        _request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        return ()

    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=()),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )
    ctx = SimpleNamespace(
        instance_id=InstanceId("web-search-lifecycle-instance"),
        require_permissions=RecordingSearchPermissions().require_permissions,
        task_id="task-web-1",
        context_id=ContextId("context-web-1"),
        run_id=RunId("run-web-1"),
        step_id="step-web-1",
        network_egress=TransportBackedEgress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
        active_model_metadata=_selected_model(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
        ),
    )
    ctx.run_owned_operations = PreparedProviderSearchFixture(
        ctx.active_model_metadata, provider_search
    )
    with pytest.raises(SearchHandleFailure) as prepared_failure:
        await search_envelope(driver, {"query": "docs"}, ctx)
    assert (
        prepared_failure.value.completion.error.details["provider"]
        == WebSearchProvider.PROVIDER.value
    )
    with pytest.raises(WebSearchProviderError) as exc_info:
        await _host_provider_search(
            driver,
            provider_search,
            ProviderModelConfig(
                model_name="gpt-5.4",
                provider="responses",
                api_base="https://search.example/v1",
                api_key="global-placeholder",
            ),
        )
    assert exc_info.value.provider is WebSearchProvider.PROVIDER


@pytest.mark.asyncio
async def test_a_refused_route_is_asked_again_and_states_each_refusal() -> None:
    answers = ["first refusal", "second refusal"]
    calls = 0

    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        nonlocal calls
        calls += 1
        raise search_status_error(
            query=request.query,
            num=request.num_results,
            status_code=400,
            body=json.dumps({"error": {"message": answers[calls - 1]}}).encode(),
            credentials=(request.api_key,),
        )

    provider_config = SearchProviderConfig(
        provider=WebSearchProvider.PROVIDER,
        executor=provider_search,
        model_config=ProviderModelConfig(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
            api_key="global-placeholder",  # pragma: allowlist secret
        ),
    )

    stated: list[str] = []
    for _ in answers:
        with pytest.raises(WebSearchProviderError) as exc_info:
            await _run_route(
                MagicMock(),
                "docs",
                2,
                provider_config,
                _ctx().network_egress,
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.upstream_error is not None
        stated.append(exc_info.value.upstream_error.message)

    assert stated == answers


@pytest.mark.asyncio
async def test_a_finished_response_without_results_states_what_the_model_wrote() -> (
    None
):
    async def provider_search(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        state = SearchStreamState()
        collect_responses_web_search_event(
            {"type": "response.output_text.delta", "delta": "I could not search."},
            state,
        )
        collect_responses_web_search_event(
            {
                "type": "response.completed",
                "response": {"output": [{"type": "message", "content": []}]},
            },
            state,
        )
        return rows_or_empty_error(
            query=request.query,
            num=request.num_results,
            state=state,
            credentials=(request.api_key,),
        )

    provider_config = SearchProviderConfig(
        provider=WebSearchProvider.PROVIDER,
        executor=provider_search,
        model_config=ProviderModelConfig(
            model_name="gpt-5.4",
            provider="responses",
            api_base="https://search.example/v1",
            api_key="global-placeholder",  # pragma: allowlist secret
        ),
    )

    with pytest.raises(WebSearchProviderError) as exc_info:
        await _run_route(
            MagicMock(),
            "docs",
            2,
            provider_config,
            _ctx().network_egress,
        )

    assert exc_info.value.answer_text == "I could not search."
    assert exc_info.value.details()["answer_text"] == "I could not search."


def test_a_stored_result_with_route_fields_reads_as_query_and_results() -> None:
    stored = {
        "results": [
            {"rank": 1, "title": "Docs", "url": "https://docs.example", "snippet": None}
        ],
        "query": "docs",
        "backend": "provider",
        "fallback_used": False,
        "attempted_backends": ["provider"],
    }

    assert WebSearchHandle.result_value(stored) == {
        "query": "docs",
        "results": stored["results"],
    }


@pytest.mark.asyncio
async def test_provider_search_refuses_without_actual_selected_model() -> None:
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=()),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )
    with pytest.raises(ValueError):
        await driver.prepare(WebSearchArgs(query="docs"), _ctx())


async def _default_endpoint_executor(
    _request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    return ()


def _fixture_search_route(
    configuration: ProviderModelMetadata,
) -> PreparedProviderSearchRoute:
    base = configuration.api_base or "https://provider.example/v1"
    return PreparedProviderSearchRoute(
        model=configuration.model_name,
        api_base=base,
        endpoint_identity=f"{base}/search",
    )


@pytest.mark.parametrize(
    ("provider", "wire", "search", "base", "accepted"),
    (
        (
            "openai",
            WireProtocol.OPENAI_CHAT_COMPLETIONS,
            WireProtocol.OPENAI_RESPONSES,
            None,
            True,
        ),
        (
            "openai",
            WireProtocol.OPENAI_CHAT_COMPLETIONS,
            WireProtocol.OPENAI_RESPONSES,
            "http://127.0.0.1:9/v1",
            False,
        ),
        (
            "responses",
            WireProtocol.OPENAI_RESPONSES,
            WireProtocol.OPENAI_RESPONSES,
            "https://search.example/v1",
            True,
        ),
        (
            "claude-code",
            WireProtocol.ANTHROPIC_MESSAGES,
            WireProtocol.ANTHROPIC_MESSAGES,
            "http://127.0.0.1:9/v1",
            True,
        ),
        (
            "openai",
            WireProtocol.OPENAI_CHAT_COMPLETIONS,
            WireProtocol.OPENAI_CHAT_COMPLETIONS,
            "https://gateway.example/v1",
            True,
        ),
    ),
)
def test_provider_route_preparation_preserves_compatible_endpoint_overrides(
    provider: str,
    wire: WireProtocol,
    search: WireProtocol,
    base: str | None,
    accepted: bool,
) -> None:
    capability = ProviderCapability(
        provider_name=provider,
        wire_protocol=wire,
        search_protocol=search,
        search_executor=_default_endpoint_executor,
        search_route_preparer=_fixture_search_route,
    )
    configuration = ProviderModelMetadata(
        model_name="selected-model", provider=provider, api_base=base
    )
    if not accepted:
        with pytest.raises(ValueError):
            capability.prepare_search_route(configuration)
        return
    route = capability.prepare_search_route(configuration)
    assert route.model == configuration.model_name
    assert route.api_base == (base or "https://provider.example/v1")
    assert route.endpoint_identity == f"{route.api_base}/search"


def test_provider_route_preparation_refuses_another_provider_configuration() -> None:
    capability = ProviderCapability(
        provider_name="openai",
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        search_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        search_executor=_default_endpoint_executor,
        search_route_preparer=_fixture_search_route,
    )
    with pytest.raises(ValueError):
        capability.prepare_search_route(
            ProviderModelMetadata(model_name="selected-model", provider="responses")
        )
