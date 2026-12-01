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
    locator_surface_generated,
    operation_budget,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitResult

# The sentence that watches a live page by being woken: a wait's readiness
# wakes the Task only where the work lifecycle keeps event wakes, so it is a
# work passage.
_WATCH_BY_WAKE = (
    " A live page updates itself, so a change is best awaited in the page: "
    "express it as a JavaScript condition against a baseline passed in "
    "arg, start the wait with timeout=0 when it should watch until the "
    "condition holds (Playwright's "
    f"{locator_surface_generated.PLAYWRIGHT_DEFAULT_TIMEOUT_MS} ms applies "
    "otherwise), and re-arm from the new baseline. A result whose held_at_start "
    "is true was already true when the wait started, so its wake is no new "
    "event. Keep a page for watching and act on another."
)


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    """The passage of the browser docs that teaches a wake only work keeps."""

    return (TaughtPassage(module="work", passage=_WATCH_BY_WAKE),)


def get_module_docs() -> ModuleDocs:
    """Return module-owned browser prose."""
    prompt_summary = (
        "await browser.create() opens a session, await session.new_page() a page, "
        "and await page.goto(url) loads an HTTP or HTTPS page; data/blob URLs are "
        "limited to same-page subresources. From there it follows Playwright's "
        "names, e.g. page.get_by_role(...).click(), but its returns and waits "
        "differ: read await man('PageHandle') before first use. Read a page with "
        "page.aria_snapshot(): a [ref=eN] in it is the locator "
        "page.locator('aria-ref=eN'); on a large page pass depth= first to see "
        "its skeleton. Use inner_text() when only the visible text is needed; "
        "content() is the full raw HTML, the last resort. "
        "A call made in the Step takes no timeout argument and waits at most "
        "${in_step_bound_ms} milliseconds, or what the Step has left. A wait "
        "that returns a Handle takes Playwright's timeout in milliseconds "
        "(${playwright_default_timeout_ms} unless named; 0 for no limit). "
        "Observe a page change with page.wait_for_function or locator.wait_for; "
        "these return Handles whose results state what happened."
    )
    info_doc = "\n".join(
        (
            prompt_summary,
            "Signatures live on "
            "await man('BrowserSession'), await man('PageHandle'), await man('LocatorHandle'), "
            "and await man('BrowserWaitHandle'); a single method is "
            "await man('PageHandle.goto'). What is not offered raises AttributeError "
            "naming why and what to use. "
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
                locator_surface_generated,
                "PLAYWRIGHT_DEFAULT_TIMEOUT_MS",
            ),
        ),
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    """Return the named browser Shapes."""

    return (
        shape_doc_from_model(
            BrowserWaitResult,
            name="BrowserWaitResultDict",
            summary="Result of one settled browser wait, returned by the BrowserWaitHandle.get method.",
            descriptions={
                "wait_kind": "Which wait settled: page_event, locator_state, page_url, page_load, page_function, or locator_function.",
                "value": "The truthy JSON a page condition's expression returned; null for every other wait kind.",
                "held_at_start": "Whether the condition already held when the wait started, so its wake was no new event; null for an event wait.",
            },
            type_text={
                "wait_kind": "str",
                "value": "JsonValue | None",
                "held_at_start": "bool | None",
            },
        ),
    )
