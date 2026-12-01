"""Prose documentation for the web module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.execution.workdir import PRIVATE_DOWNLOADS_ROOT_RELATIVE
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    ShapeFieldDoc,
    shape_doc_from_model,
)
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.web.driver import WebSearchItem, WebSearchResultsView
from perdura.plugins.builtin.web.http_request import (
    INLINE_BODY_LIMIT_TEXT,
)

# The sentence of the web docs that parks downloads on a WorkItem.
LONG_DOWNLOAD_WORK_ITEM_WAIT = " For long downloads, await item.wait([...]) on a WorkItem you hold, then await suspend(); read the delivered result when you continue."


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    """The passages of the web docs that teach work."""

    return (TaughtPassage(module="work", passage=LONG_DOWNLOAD_WORK_ITEM_WAIT),)


def get_module_docs() -> ModuleDocs:
    """Return module-owned web prose."""
    prompt_summary = "Each call returns a Handle immediately; get() gives a dict for search and request, and a path str for download. A request dict includes status_code, headers and ok; a JSON body is under ['json'], not a json() method. An HTTP error status is still a response; inspect ok. To read static pages or many pages, use web.request(..., markdown=True); for pages built by scripts, pagination or login, use the browser; to find pages, use web.search."
    info_doc = (
        "To overlap searches, requests or downloads, start every Handle first, then read each with await handle.get() in the same Step."
        + LONG_DOWNLOAD_WORK_ITEM_WAIT
    )
    return ModuleDocs(prompt_summary=prompt_summary, info_doc=info_doc)


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return named public web shapes."""
    web_search_item = shape_doc_from_model(
        WebSearchItem,
        name="WebSearchItemDict",
        summary="One ranked search hit in a web search result.",
        descriptions={
            "rank": "One-based rank in the returned result list.",
            "title": "Result title text.",
            "url": "Canonical result URL.",
            "snippet": "Short excerpt of the result page; None when the search gave none.",
        },
        type_text={
            "rank": "int",
            "title": "str",
            "url": "str",
            "snippet": "str | None",
        },
    )
    web_search_results = shape_doc_from_model(
        WebSearchResultsView,
        name="WebSearchResultsDict",
        summary="The value returned by the WebSearchHandle.get method.",
        descriptions={
            "query": "The query that was searched.",
            "results": "Ranked search hits.",
        },
        type_text={
            "query": "str",
            "results": "list[WebSearchItemDict]",
        },
    )
    return (
        web_search_item,
        web_search_results,
        ShapeDoc(
            name="WebResponseDict",
            summary="The response returned by the WebRequestHandle.get method: what a requests.Response holds as data.",
            fields=(
                ShapeFieldDoc(
                    name="status_code",
                    type_text="int",
                    description="HTTP status code.",
                ),
                ShapeFieldDoc(
                    name="reason",
                    type_text="str",
                    description="HTTP reason phrase.",
                ),
                ShapeFieldDoc(
                    name="ok",
                    type_text="bool",
                    description="True when status_code is less than 400.",
                ),
                ShapeFieldDoc(
                    name="url",
                    type_text="str",
                    description="Final URL after redirects.",
                ),
                ShapeFieldDoc(
                    name="headers",
                    type_text="dict[str, str]",
                    description="Response headers, names in lower case.",
                ),
                ShapeFieldDoc(
                    name="cookies",
                    type_text="dict[str, str]",
                    description="Every cookie the exchange set, redirect hops included.",
                ),
                ShapeFieldDoc(
                    name="history",
                    type_text="list[dict]",
                    description="One {status_code, reason, url, headers} per redirect followed, oldest first.",
                ),
                ShapeFieldDoc(
                    name="encoding",
                    type_text="str | None",
                    description="The charset the text was decoded with; None for a binary body.",
                ),
                ShapeFieldDoc(
                    name="elapsed",
                    type_text="float | None",
                    description="Seconds from sending to the end of the body.",
                ),
                ShapeFieldDoc(
                    name="content_type",
                    type_text="str",
                    description="Media type of the response, without parameters.",
                ),
                ShapeFieldDoc(
                    name="kind",
                    type_text='"json" | "text" | "binary"',
                    description="What the body is.",
                ),
                ShapeFieldDoc(
                    name="size_bytes",
                    type_text="int | None",
                    description="Length of the body as received.",
                ),
                ShapeFieldDoc(
                    name="body",
                    type_text='"inline" | "file" | "not_kept"',
                    description=f"Where the body is: inline under json or text when it is text or JSON of at most {INLINE_BODY_LIMIT_TEXT}; otherwise a file at content_path. not_kept only for a response recorded before bodies were kept.",
                ),
                ShapeFieldDoc(
                    name="json",
                    type_text="object | None",
                    description="The parsed body when kind is json and body is inline; otherwise None.",
                ),
                ShapeFieldDoc(
                    name="text",
                    type_text="str | None",
                    description="The decoded body when kind is text and body is inline; otherwise None.",
                ),
                ShapeFieldDoc(
                    name="markdown",
                    type_text="str | None",
                    description="The main content of an HTML page as Markdown (headings, paragraphs, lists, tables, links) when markdown=True was passed; None otherwise, for a response that is not HTML, and for a page with no extractable main content such as one built by scripts. The raw body stays in text or at content_path.",
                ),
                ShapeFieldDoc(
                    name="title",
                    type_text="str | None",
                    description="The title of the page whose markdown was extracted; otherwise None.",
                ),
                ShapeFieldDoc(
                    name="content_path",
                    type_text="str | None",
                    description=f"Absolute path of the body under me.agentdir/{PRIVATE_DOWNLOADS_ROOT_RELATIVE}/ when body is file; otherwise None.",
                ),
            ),
        ),
    )
