"""Provider server-side web-search executor contract and shared SSE helpers.

A provider that can run server-side web search declares a
``ProviderSearchExecutor`` on its ``ProviderCapability``. The Web plugin hands
the provider the Host egress factory; the provider owns its fixed endpoint and
creates the client for that endpoint. The streaming helpers here are
provider-agnostic and shared by every provider executor.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.permission import ServicePermissionObject
from perdura.abi.plugin.security import SecretMask
from perdura.abi.plugin.upstream_error import (
    UpstreamErrorText,
    error_body,
    upstream_error_text,
)
from perdura.primitive.text import clip_cell

if TYPE_CHECKING:
    from perdura.abi.execution.search_admission import ModelSearchAdmission

_RESPONSES_TERMINAL_EVENT_TYPES = frozenset(
    {"response.completed", "response.incomplete", "response.failed", "error"}
)
_REQUEST_REFUSAL_STATUS_CODES = frozenset({400, 404, 422})
_TRACKING_QUERY_PREFIX = "utm_"
# A Responses result snippet opens with upstream control text: citation
# markers wrapped in private-use characters, then a word-limit tag.
_RESPONSES_SNIPPET_CONTROL_PREFIX = re.compile(
    r"\A(?:\s*\ue200[^\ue201]*\ue201)*\s*(?:\[wordlim:\s*\d+\]\s*)?"
)
_RESPONSES_SNIPPET_MAX_CHARS = 300


class WebSearchProvider(StrEnum):
    TAVILY = "tavily"
    BRAVE = "brave"
    SERPAPI = "serpapi"
    JINA = "jina"
    PROVIDER = "provider"


USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS: tuple[WebSearchProvider, ...] = (
    WebSearchProvider.TAVILY,
    WebSearchProvider.BRAVE,
    WebSearchProvider.SERPAPI,
    WebSearchProvider.JINA,
)


class ProviderSearchError(Exception):
    """Provider search failure the web plugin's selected route understands."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        status_code: int | None = None,
        upstream_error: UpstreamErrorText | None = None,
        answer_text: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        # What the upstream answered, under the one bound and mask.
        self.upstream_error = upstream_error
        # What the model wrote when its search returned no rows.
        self.answer_text = answer_text


@dataclass(frozen=True)
class ProviderSearchRow:
    """One unranked search result row produced by a provider executor."""

    title: str
    url: str
    snippet: str | None = None


@dataclass(frozen=True)
class PreparedProviderSearchRoute:
    """Provider-owned route metadata, frozen before credentials are acquired."""

    model: str
    api_base: str
    endpoint_identity: str

    def __post_init__(self) -> None:
        if not self.model.strip() or not self.api_base or not self.endpoint_identity:
            raise ValueError("Provider search requires a concrete model and endpoint")


@dataclass(frozen=True)
class ProviderSearchRequest:
    """One server-side search request handed to a provider executor."""

    query: str
    num_results: int
    egress: HostConfiguredEgressFactory
    model: str = ""
    api_base: str | None = None
    api_key: str | None = None
    auth_file: Path | None = None
    deadline: LocalDeadline | None = None
    # Native search revalidates its admission before a provider rereads a login.
    admit_credential_resend: Callable[[], Awaitable[None]] | None = field(
        default=None, repr=False
    )


type ProviderSearchExecutor = Callable[
    [ProviderSearchRequest],
    Awaitable[tuple[ProviderSearchRow, ...]],
]


@dataclass(frozen=True)
class MaterializedProviderSearchCredentials:
    """One transient Host credential reading and its bounded executor."""

    executor: ProviderSearchExecutor = field(repr=False)
    mask: SecretMask = field(repr=False)


class PreparedProviderSearchPort(Protocol):
    """One Host-private effect bound to an actual selected provider service."""

    @property
    def target(self) -> ServicePermissionObject: ...

    @property
    def host_admission(self) -> ModelSearchAdmission: ...

    def bind(self, operation_id: OperationId) -> PreparedProviderSearchPort:
        """The search itself: it belongs to the call that prepared it."""
        ...

    async def invoke(
        self,
        query: str,
        num_results: int,
        deadline: LocalDeadline | None,
    ) -> tuple[ProviderSearchRow, ...]: ...


@dataclass
class SearchStreamState:
    """Accumulates rows and diagnostics across a provider search SSE stream."""

    rows: list[dict[str, str]] = field(default_factory=list)
    result_rows: list[ProviderSearchRow] = field(default_factory=list)
    event_type_counts: dict[str, int] = field(default_factory=dict)
    search_call_observed: bool = False
    message_output_observed: bool = False
    terminal_event_type: str = ""
    stream_end_reason: str = "eof"
    first_results_complete: bool = False
    answer_parts: list[str] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        """Whether nothing later in the stream can change the rows returned.

        The one answer every transport asks before it reads another event.
        """

        return self.first_results_complete or bool(self.terminal_event_type)

    def complete_search_call(self, *, has_complete_rows: bool) -> None:
        """Record that one hosted search call has completed.

        A complete row is one no later event changes. The first completed
        call that leaves one finishes the search; a call that leaves none,
        such as an open-page action or a search without hits, does not.
        """

        self.search_call_observed = True
        if has_complete_rows and not self.finished:
            self.first_results_complete = True
            self.stream_end_reason = "first_results"

    def observe_event_type(self, event_type: str) -> None:
        if not event_type:
            return
        self.event_type_counts[event_type] = (
            self.event_type_counts.get(event_type, 0) + 1
        )
        if (
            event_type in _RESPONSES_TERMINAL_EVENT_TYPES
            or event_type == "message_stop"
        ):
            self.terminal_event_type = event_type
            self.stream_end_reason = "terminal_event"

    def append_answer_text(self, text: object) -> None:
        """Keep what the model wrote, for a search that ends with no rows."""

        if isinstance(text, str) and text:
            self.answer_parts.append(text)

    def append_row(self, *, title: object, url: object) -> None:
        normalized_url = str(url or "")
        if not normalized_url:
            return
        self.rows.append({"title": str(title or ""), "url": normalized_url})

    def append_result_row(self, *, title: object, url: object, snippet: object) -> None:
        normalized_url = str(url or "")
        if not normalized_url:
            return
        self.result_rows.append(
            ProviderSearchRow(
                title=str(title or ""),
                url=normalized_url,
                snippet=snippet if isinstance(snippet, str) and snippet else None,
            )
        )


def parse_sse_json(line: str) -> dict[str, object] | None:
    if not line.startswith("data:"):
        return None
    raw = line[len("data:") :].strip()
    if not raw or raw == "[DONE]":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): value for key, value in parsed.items()}


def mapping_value(source: object, key: str) -> object:
    if isinstance(source, Mapping):
        for raw_key, value in source.items():
            if isinstance(raw_key, str) and raw_key == key:
                return value
    return None


def search_status_error(
    *,
    query: str,
    num: int,
    status_code: int,
    body: bytes,
    credentials: Iterable[str | None],
    parsed_body: Mapping[str, object] | None = None,
    text: str = "",
) -> ProviderSearchError:
    """The failure of one refused search request, stating what the upstream said.

    ``body`` is the raw response body. A caller whose client already parsed
    the error object passes it as ``parsed_body``, with the client's own
    message as ``text``.
    """

    response_text = body.decode("utf-8", errors="replace") if body else text
    stated_body = parsed_body
    if stated_body is None and body:
        try:
            stated_body = error_body(json.loads(response_text))
        except json.JSONDecodeError:
            stated_body = None
    upstream = upstream_error_text(
        body=stated_body,
        text=response_text,
        error_type=f"HTTP {status_code}",
        credentials=credentials,
        status=status_code,
    )
    return ProviderSearchError(
        "provider web search request failed: "
        f"query={query!r}, num_results={num}, upstream={upstream.as_sentence()}",
        retryable=_is_retryable_status(status_code),
        status_code=status_code,
        upstream_error=upstream,
    )


def is_search_request_refusal(status_code: int | None) -> bool:
    """Whether an upstream status refuses the request as it was written."""

    return status_code in _REQUEST_REFUSAL_STATUS_CODES


def rows_or_empty_error(
    *,
    query: str,
    num: int,
    state: SearchStreamState,
    credentials: Iterable[str | None],
) -> tuple[ProviderSearchRow, ...]:
    rows = _result_rows(state) or _source_and_citation_rows(state)
    if rows:
        return rows
    written = "".join(state.answer_parts).strip()
    answer_text = (
        upstream_error_text(
            body=None, text=written, error_type="", credentials=credentials
        ).message
        if written
        else None
    )
    raise ProviderSearchError(
        "provider web search returned no extractable results: "
        f"query={query!r}, num_results={num}, "
        f"event_type_counts={state.event_type_counts!r}, "
        f"search_call_observed={state.search_call_observed}, "
        f"message_output_observed={state.message_output_observed}, "
        f"terminal_event_type={state.terminal_event_type!r}, "
        f"stream_end_reason={state.stream_end_reason!r}"
        + ("" if answer_text is None else f", answer_text={answer_text!r}"),
        retryable=True,
        answer_text=answer_text,
    )


def _result_rows(state: SearchStreamState) -> tuple[ProviderSearchRow, ...]:
    """Result rows in upstream order, each URL once."""

    by_url: dict[str, ProviderSearchRow] = {}
    for row in state.result_rows:
        by_url.setdefault(row.url, row)
    return tuple(by_url.values())


def _source_and_citation_rows(
    state: SearchStreamState,
) -> tuple[ProviderSearchRow, ...]:
    """Source and citation rows, one per URL, titled by whichever row has one.

    A source names a URL without a title, and its citation repeats that URL
    with tracking parameters and a title, so the two meet on the URL without
    those parameters.
    """

    titles_by_url: dict[str, str] = {}
    for row in state.rows:
        url = _without_tracking_parameters(row.get("url", ""))
        if not url:
            continue
        titles_by_url[url] = titles_by_url.get(url) or row.get("title", "")
    return tuple(
        ProviderSearchRow(title=title, url=url) for url, title in titles_by_url.items()
    )


def _without_tracking_parameters(url: str) -> str:
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [
        (key, value)
        for key, value in pairs
        if not key.lower().startswith(_TRACKING_QUERY_PREFIX)
    ]
    if len(kept) == len(pairs):
        return url
    return urlunsplit(parts._replace(query=urlencode(kept)))


# The `include` entries of a Responses web-search request. The first form asks
# for result rows; an upstream that refuses it is asked once more with the
# second, whose rows are the call's sources and the message's citations.
RESPONSES_WEB_SEARCH_INCLUDE: tuple[str, ...] = (
    "web_search_call.results",
    "web_search_call.action.sources",
)
RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS: tuple[str, ...] = (
    "web_search_call.action.sources",
)


def responses_result_snippet(value: object) -> str | None:
    """A Responses result snippet without its control prefix, bounded."""

    if not isinstance(value, str):
        return None
    text = _RESPONSES_SNIPPET_CONTROL_PREFIX.sub("", value, count=1).strip()
    if not text:
        return None
    return clip_cell(text, _RESPONSES_SNIPPET_MAX_CHARS, at_word=True)


def collect_responses_web_search_event(
    event: Mapping[str, object], state: SearchStreamState
) -> None:
    """Collect web-search sources from one OpenAI Responses SSE event."""

    event_type = str(event.get("type") or "")
    state.observe_event_type(event_type)
    if event_type == "response.output_text.delta":
        state.append_answer_text(event.get("delta"))
    if "web_search_call" in event_type:
        state.search_call_observed = True
        _collect_responses_result_rows(mapping_value(event, "results"), state)
        _collect_responses_source_rows(
            mapping_value(mapping_value(event, "action"), "sources"), state
        )
    if event_type == "response.output_item.done":
        _collect_responses_output_item(event.get("item"), state)
        return
    if event_type not in _RESPONSES_TERMINAL_EVENT_TYPES:
        return
    response = event.get("response")
    output = mapping_value(response, "output")
    if isinstance(output, list):
        for item in output:
            _collect_responses_output_item(item, state)


def collect_chat_completions_web_search_event(
    event: Mapping[str, object], state: SearchStreamState
) -> None:
    """Collect web-search sources from one OpenAI Chat Completions SSE chunk.

    Chat Completions carries hosted web-search results as `url_citation`
    annotations on the assistant message: on `choices[].delta.annotations`
    while streaming and on `choices[].message.annotations` when a chunk
    carries a whole message. A chunk declares no `type`, so its `object`
    discriminator is what the stream diagnostics observe.
    """

    state.observe_event_type(str(event.get("object") or ""))
    choices = event.get("choices")
    if not isinstance(choices, list):
        return
    for choice in choices:
        for key in ("delta", "message"):
            part = mapping_value(choice, key)
            if part is None:
                continue
            state.message_output_observed = True
            state.append_answer_text(mapping_value(part, "content"))
            _collect_chat_completions_annotations(
                mapping_value(part, "annotations"), state
            )


def _collect_chat_completions_annotations(
    annotations: object, state: SearchStreamState
) -> None:
    if not isinstance(annotations, list):
        return
    for annotation in annotations:
        if mapping_value(annotation, "type") != "url_citation":
            continue
        state.search_call_observed = True
        # The citation payload is nested under its own key; the flat shape is
        # accepted too so one collector reads both without a second authority.
        citation = mapping_value(annotation, "url_citation")
        source = annotation if citation is None else citation
        state.append_row(
            title=mapping_value(source, "title"),
            url=mapping_value(source, "url"),
        )


# The Anthropic Messages protocol's own wire constants. They sit beside that
# protocol's result collector rather than in either provider plugin, because
# both Anthropic routes -- the subscription one and the API-key one -- send
# them and they belong to the protocol, not to how a caller authorizes. The
# endpoint they pair with is https://api.anthropic.com/v1/messages, which is
# also what ProviderCapability derives as the Anthropic Messages request path.
ANTHROPIC_MESSAGES_API_VERSION = "2023-06-01"
ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE = "web_search_20250305"
# `max_uses` counts the searches the model may run, not the rows wanted: one
# search already returns more rows than a caller asks for.
ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES = 1


def collect_anthropic_messages_web_search_event(
    event: Mapping[str, object], state: SearchStreamState
) -> None:
    """Collect web-search results from one Anthropic Messages SSE event.

    The one parsing authority for this protocol: both the subscription route
    and the API-key route call it, and differ only in how they authorize.
    """

    state.observe_event_type(str(event.get("type") or ""))
    delta = event.get("delta")
    if mapping_value(delta, "type") == "text_delta":
        state.append_answer_text(mapping_value(delta, "text"))
    block = event.get("content_block")
    if mapping_value(block, "type") != "web_search_tool_result":
        return
    state.search_call_observed = True
    if event.get("type") != "content_block_start":
        return
    content = mapping_value(block, "content")
    if not isinstance(content, list):
        return
    for item in content:
        if mapping_value(item, "type") != "web_search_result":
            continue
        state.append_row(
            title=mapping_value(item, "title"),
            url=mapping_value(item, "url"),
        )
    state.complete_search_call(has_complete_rows=bool(state.rows))


def _collect_responses_output_item(item: object, state: SearchStreamState) -> None:
    item_type = mapping_value(item, "type")
    if item_type == "message":
        state.message_output_observed = True
        _collect_responses_url_citation_rows(mapping_value(item, "content"), state)
        return
    if item_type != "web_search_call":
        return
    action = mapping_value(item, "action")
    _collect_responses_source_rows(mapping_value(action, "sources"), state)
    _collect_responses_result_rows(mapping_value(item, "results"), state)
    # A source is not a complete row: its title is a citation on the final
    # message. Only a call that carried results finishes the search.
    state.complete_search_call(has_complete_rows=bool(state.result_rows))


def _collect_responses_url_citation_rows(
    content: object, state: SearchStreamState
) -> None:
    if not isinstance(content, list):
        return
    for part in content:
        annotations = mapping_value(part, "annotations")
        if not isinstance(annotations, list):
            continue
        for annotation in annotations:
            if mapping_value(annotation, "type") != "url_citation":
                continue
            state.append_row(
                title=mapping_value(annotation, "title"),
                url=mapping_value(annotation, "url"),
            )


def _collect_responses_result_rows(results: object, state: SearchStreamState) -> None:
    if not isinstance(results, list):
        return
    for result in results:
        state.append_result_row(
            title=mapping_value(result, "title"),
            url=mapping_value(result, "url"),
            snippet=responses_result_snippet(mapping_value(result, "snippet")),
        )


def _collect_responses_source_rows(sources: object, state: SearchStreamState) -> None:
    if not isinstance(sources, list):
        return
    for source in sources:
        state.append_row(
            title=mapping_value(source, "title"),
            url=mapping_value(source, "url"),
        )


def _is_retryable_status(status_code: int) -> bool:
    return status_code in {401, 402, 403, 429, 432, 433} or status_code >= 500


__all__ = [
    "ANTHROPIC_MESSAGES_API_VERSION",
    "ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES",
    "ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE",
    "RESPONSES_WEB_SEARCH_INCLUDE",
    "RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS",
    "USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS",
    "MaterializedProviderSearchCredentials",
    "PreparedProviderSearchPort",
    "PreparedProviderSearchRoute",
    "ProviderSearchError",
    "ProviderSearchExecutor",
    "ProviderSearchRequest",
    "ProviderSearchRow",
    "SearchStreamState",
    "WebSearchProvider",
    "collect_anthropic_messages_web_search_event",
    "collect_chat_completions_web_search_event",
    "collect_responses_web_search_event",
    "is_search_request_refusal",
    "mapping_value",
    "parse_sse_json",
    "rows_or_empty_error",
    "search_status_error",
]
