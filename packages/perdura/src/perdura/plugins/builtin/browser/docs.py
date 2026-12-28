"""Prose documentation for the browser module.

Signatures are rendered from the registered tool/handle contracts by
``perdura.abi.tool.catalog``; this file carries only prose.
"""

from __future__ import annotations

from perdura.abi.tool.bounds import DeclaredBound
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.plugins.builtin.browser import (
    browser_results,
    operation_budget,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitResult

# The sentence that watches a live page by being woken: a wait's readiness
# wakes the Task only where the work lifecycle keeps event wakes, so it is a
# work passage.
_WATCH_BY_WAKE = (
    " A live page updates itself, so a change is best awaited in the page: "
    "express it as a JavaScript condition against a baseline passed in "
    "arg, start the wait with a timeout as long as the watch should last, in "
    "milliseconds (a timeout under "
    f"{operation_budget.NATIVE_MIN_TIMEOUT_MS} ms is raised to "
    f"{operation_budget.NATIVE_MIN_TIMEOUT_MS} ms), and re-arm from the new "
    "baseline. A result whose held_at_start "
    "is true was already true when the wait started, so its wake is no new "
    "event. Keep a page for watching and act on another."
)


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    """The passage of the browser docs that teaches a wake only work keeps."""

    return (TaughtPassage(module="work", passage=_WATCH_BY_WAKE),)


def get_module_docs() -> ModuleDocs:
    """Return module-owned browser prose."""
    prompt_summary = (
        "await browser.create() opens a session, await session.new_page() a page "
        "and await page.goto(url) loads it. Names follow Playwright, but returns "
        "and waits differ: read await man('PageHandle') before first use. "
        "page.aria_snapshot() reads a page; page.locator('aria-ref=eN') is a "
        "[ref=eN] in it."
    )
    info_doc = "\n".join(
        (
            prompt_summary,
            "Signatures live on "
            "await man('BrowserSession'), await man('PageHandle'), await man('LocatorHandle'), "
            "and await man('BrowserWaitHandle'); a single method is "
            "await man('PageHandle.goto'). What is not offered raises AttributeError "
            "naming why and what to use. goto loads HTTP or HTTPS pages; data and "
            "blob URLs only as same-page subresources. On a large page pass "
            "aria_snapshot depth= first. inner_text() reads only visible text; "
            "content() is the raw HTML. A call waits at most its timeout in "
            "milliseconds, else the Context's operation_timeout, else "
            "${in_step_bound_ms} milliseconds; a timeout under "
            "${native_min_timeout_ms} milliseconds is raised to it. A wait that "
            "returns a Handle defaults to ${playwright_default_timeout_ms} milliseconds "
            "and timeout=0 removes its "
            "deadline. Observe a "
            "page change with page.wait_for_function or locator.wait_for. "
            "A read that returns a string -- inner_text, content, "
            "aria_snapshot, a string from evaluate -- is returned whole at "
            "any length. A read that returns a list or dict raises when its "
            "JSON is over ${browser_read_chars} characters and cuts "
            "nothing: read a tighter locator, count(), or aria_snapshot() of "
            "one element. A wait whose value is over that budget fails the "
            f"same way.{_WATCH_BY_WAKE}",
        )
    )
    return ModuleDocs(
        prompt_summary=prompt_summary,
        info_doc=info_doc,
        bounds=(
            DeclaredBound(
                "browser_read_chars", browser_results, "BROWSER_READ_CHAR_BUDGET"
            ),
            DeclaredBound("in_step_bound_ms", operation_budget, "IN_STEP_BOUND_MS"),
            DeclaredBound(
                "playwright_default_timeout_ms",
                operation_budget,
                "PLAYWRIGHT_DEFAULT_TIMEOUT_MS",
            ),
            DeclaredBound(
                "native_min_timeout_ms", operation_budget, "NATIVE_MIN_TIMEOUT_MS"
            ),
        ),
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return the named browser Shapes."""

    return (
        shape_doc_from_model(
            BrowserWaitResult,
            name="BrowserWaitResultDict",
            summary="Result of one settled browser wait, returned by awaiting the BrowserWaitHandle.",
            descriptions={
                "wait_kind": "Which wait settled: page_event, locator_state, page_url, page_load, page_function, or locator_function.",
                "value": "The truthy JSON a page condition's expression returned; null for every other wait kind.",
                "held_at_start": "Whether the condition already held when the wait started, so its wake was no new event; null when that could not be checked and for an event wait.",
            },
            type_text={
                "wait_kind": "str",
                "value": "JsonValue | None",
                "held_at_start": "bool | None",
            },
        ),
    )
