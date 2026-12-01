"""Contract tests for the shared provider-search SSE helpers and row mapping.

The provider-agnostic streaming helpers live in ``perdura.abi.plugin.provider_search``
(single authority, shared by every provider executor); the driver owns only the
unranked-row → ``WebSearchItem`` contract mapping. Provider-specific
stream extraction is covered end-to-end in ``test_provider_search_executors``.
No network.
"""

from __future__ import annotations

import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from helpers.web_search import PreparedSearchFixture
from perdura.abi.plugin.provider_search import (
    ProviderSearchError,
    ProviderSearchRow,
    SearchStreamState,
    WebSearchProvider,
    collect_chat_completions_web_search_event,
    parse_sse_json,
    rows_or_empty_error,
    search_status_error,
)
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.web.driver import (
    PreparedWebSearch,
    SearchProviderConfig,
    WebSearchDriver,
    WebSearchItem,
)

# --- SSE line parsing (shared sdk helper) ---


def test_parse_sse_json_reads_data_object() -> None:
    assert parse_sse_json('data: {"type": "ping"}') == {"type": "ping"}


def test_parse_sse_json_ignores_done_and_non_data_and_garbage() -> None:
    assert parse_sse_json("data: [DONE]") is None
    assert parse_sse_json("event: content_block_start") is None
    assert parse_sse_json("data: not-json") is None
    assert parse_sse_json('data: ["not", "an", "object"]') is None


# --- Row accumulation (shared sdk helper) ---


def test_stream_state_appends_rows_and_drops_empty_urls() -> None:
    state = SearchStreamState()
    state.append_row(title="Python 3.13", url="https://python.org/3.13")
    state.append_row(title="no-url", url="")
    state.append_row(title=None, url="https://only-url")

    assert state.rows == [
        {"title": "Python 3.13", "url": "https://python.org/3.13"},
        {"title": "", "url": "https://only-url"},
    ]


def test_stream_state_observes_terminal_event_type() -> None:
    state = SearchStreamState()
    state.observe_event_type("response.output_item.done")
    state.observe_event_type("response.completed")

    assert state.terminal_event_type == "response.completed"
    assert state.stream_end_reason == "terminal_event"
    assert state.event_type_counts["response.output_item.done"] == 1


@pytest.mark.parametrize(
    "event_type",
    ("response.completed", "response.incomplete", "response.failed", "error"),
)
def test_stream_state_observes_all_responses_terminal_event_types(
    event_type: str,
) -> None:
    state = SearchStreamState()

    state.observe_event_type(event_type)

    assert state.terminal_event_type == event_type
    assert state.stream_end_reason == "terminal_event"


def test_empty_stream_diagnostics_distinguish_eof_from_terminal_event() -> None:
    eof_state = SearchStreamState()
    with pytest.raises(ProviderSearchError) as eof_error:
        rows_or_empty_error(query="q", num=1, state=eof_state, credentials=())

    terminal_state = SearchStreamState()
    terminal_state.observe_event_type("response.failed")
    with pytest.raises(ProviderSearchError) as terminal_error:
        rows_or_empty_error(query="q", num=1, state=terminal_state, credentials=())

    assert "stream_end_reason='eof'" in str(eof_error.value)
    assert "stream_end_reason='terminal_event'" in str(terminal_error.value)
    assert "terminal_event_type='response.failed'" in str(terminal_error.value)


def test_a_stream_with_no_rows_states_what_the_model_wrote() -> None:
    state = SearchStreamState()
    collect_chat_completions_web_search_event(
        {"choices": [{"delta": {"content": "I did not "}}]}, state
    )
    collect_chat_completions_web_search_event(
        {"choices": [{"delta": {"content": "search."}}]}, state
    )

    with pytest.raises(ProviderSearchError) as excinfo:
        rows_or_empty_error(query="q", num=1, state=state, credentials=())

    assert excinfo.value.answer_text == "I did not search."
    assert excinfo.value.retryable is True


def test_a_stream_with_no_rows_and_no_text_states_no_answer() -> None:
    with pytest.raises(ProviderSearchError) as excinfo:
        rows_or_empty_error(query="q", num=1, state=SearchStreamState(), credentials=())

    assert excinfo.value.answer_text is None


@pytest.mark.parametrize("status_code", (400, 404, 422, 500))
def test_a_refused_request_states_the_upstreams_status_and_error(
    status_code: int,
) -> None:
    body = b'{"error": {"message": "web_search is not enabled", "code": "tool_off"}}'

    error = search_status_error(
        query="q", num=1, status_code=status_code, body=body, credentials=()
    )

    assert error.status_code == status_code
    assert error.upstream_error is not None
    assert error.upstream_error.as_details() == {
        "message": "web_search is not enabled",
        "code": "tool_off",
        "status": status_code,
    }


def test_a_refusal_that_is_not_json_states_its_text_with_the_credential_masked() -> (
    None
):
    error = search_status_error(
        query="q",
        num=1,
        status_code=400,
        body=b"key sk-fixture-credential is not allowed to search",
        credentials=("sk-fixture-credential",),
    )

    assert error.upstream_error is not None
    assert error.upstream_error.message == (
        f"key {CREDENTIAL_MASK} is not allowed to search"
    )


# --- Row -> result contract mapping (driver helper) ---


async def test_provider_rows_rank_dedupe_and_leave_a_missing_snippet_none() -> None:
    rows = (
        ProviderSearchRow(title="A", url="https://a"),
        ProviderSearchRow(title="A-dup", url="https://a"),  # duplicate url dropped
        ProviderSearchRow(title="B", url="https://b", snippet=""),
        ProviderSearchRow(title="C", url="https://c", snippet="about c"),
        ProviderSearchRow(title="no-url", url=""),  # empty url dropped
    )

    results = await _ranked_results(rows, num=10)

    assert results == [
        WebSearchItem(rank=1, title="A", url="https://a", snippet=None),
        WebSearchItem(rank=2, title="B", url="https://b", snippet=None),
        WebSearchItem(rank=3, title="C", url="https://c", snippet="about c"),
    ]


async def test_provider_rows_respect_num_limit() -> None:
    rows = tuple(ProviderSearchRow(title=f"t{i}", url=f"https://{i}") for i in range(5))

    results = await _ranked_results(rows, num=2)

    assert [row.url for row in results] == ["https://0", "https://1"]
    assert [row.rank for row in results] == [1, 2]


async def _ranked_results(rows, *, num):
    async def execute(request):
        return rows

    driver = WebSearchDriver(
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500))
        )
    )
    prepared = PreparedWebSearch(
        query="query",
        num_results=num,
        provider=SearchProviderConfig(
            provider=WebSearchProvider.PROVIDER, executor=execute
        ),
        host_admission=PreparedSearchFixture(
            WebSearchProvider.TAVILY, "fixture"
        ).host_admission,
    )
    try:
        return (await driver.run(prepared, deadline=create_local_deadline(30))).results
    finally:
        await driver.shutdown()
