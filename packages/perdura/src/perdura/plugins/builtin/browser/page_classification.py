"""One classification row for every public member of Playwright's `Page` and `BrowserContext`.

The same table as `locator_classification`, for the other two classes the Agent
holds: a page, and the session it was opened in. What a member is called, what it
takes and what it returns come from Playwright's own signatures through
`generate_browser_locator_surface.py`. What only a person can decide is here: whether
a member is exposed, what it may do, which authority it needs, and, for a member
that is not exposed, why. A member Playwright has and this table lacks is
unreachable, and a row for a member Playwright no longer has stops the generator.
"""

from __future__ import annotations

from perdura.abi.tool.control_status import ControlState
from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.browser.browser_results import BROWSER_READ_CHAR_BUDGET
from perdura.plugins.builtin.browser.browser_summaries import (
    NAVIGATION_RESPONSE_FIELDS,
)
from perdura.plugins.builtin.browser.locator_classification import (
    AI_SNAPSHOT_DEFAULT,
    CALLBACK,
    LIVE_OBJECT,
    SAVED_SCREENSHOT,
    ClassificationRow,
    chain_row,
    excluded_row,
    read_row,
)
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMemberKind,
    PermissionClass,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    PAGE_CONDITION_MIN_POLLING_MS,
    PAGE_CONDITION_POLLING_MS,
)

_NEW_AUTHORITY = "grants an authority this surface does not give the Agent: {what}"
_RESPONSE_FACTS = (
    "returns None when Playwright does, and otherwise a plain dict of the "
    f"response's {', '.join(NAVIGATION_RESPONSE_FIELDS[:-1])} and "
    f"{NAVIGATION_RESPONSE_FIELDS[-1]}, not Playwright's live Response object"
)
_CLOSE_STATUS = (
    f"Returns the control status, not Playwright's None: {ControlState.CLOSED.value}, "
    f"or {ControlState.ALREADY_ENDED.value} when it was closed before."
)
_FRAME_ROUTE = "reach an iframe with page.frame_locator(selector)"
_HANDLE_WAIT = "Returns at once. Awaiting the Handle returns a bounded summary."


def _state_row(name: str, description: str) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.STATE,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        description=description,
        replaces_playwright_prose=bool(description),
    )


def _navigation_row(
    name: str, what: str, *, info_entry: bool = False
) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.NAVIGATION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        description=(f"{what} It {_RESPONSE_FACTS}."),
        adapter=ResultAdapter.RESPONSE,
        info_entry=info_entry,
        replaces_playwright_prose=True,
    )


def _page_action_row(
    name: str, description: str = "", *, info_entry: bool = False
) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.PAGE_ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.OWN_RESOURCE,
        description=description,
        info_entry=info_entry,
        replaces_playwright_prose=bool(description),
    )


def _summary_row(name: str, returns: str, description: str) -> ClassificationRow:
    """A read whose result is a plain dict, not Playwright's live object."""
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.OWN_RESOURCE,
        description=description,
        adapter=ResultAdapter.SUMMARY,
        returns=returns,
        info_entry=True,
        replaces_playwright_prose=bool(description),
    )


def _selector_form_row(name: str) -> ClassificationRow:
    """A Page member that is the Locator's member with a selector in front."""
    return excluded_row(name, f"duplicates page.locator(selector).{name}(...)")


def _event_wait_row() -> ClassificationRow:
    return ClassificationRow(
        name="wait_for_event",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait for one supported Page lifecycle event and "
            "returns a BrowserWaitHandle immediately. The predicate callback is "
            "not exposed. " + _HANDLE_WAIT
        ),
        withheld=("predicate",),
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        info_entry=True,
        replaces_playwright_prose=True,
    )


PAGE_CLASSIFICATION: tuple[ClassificationRow, ...] = (
    chain_row("frame_locator", info_entry=True),
    chain_row("get_by_alt_text"),
    chain_row("get_by_label"),
    chain_row("get_by_placeholder"),
    chain_row("get_by_role", info_entry=True),
    chain_row("get_by_test_id"),
    chain_row("get_by_text"),
    chain_row("get_by_title"),
    chain_row("locator", info_entry=True),
    # Selector forms: the Locator's member with a selector in front. inner_text
    # is the one offered read; the others stay excluded.
    _selector_form_row("check"),
    _selector_form_row("click"),
    _selector_form_row("dblclick"),
    _selector_form_row("dispatch_event"),
    excluded_row(
        "drag_and_drop",
        "duplicates page.locator(source).drag_to(page.locator(target))",
    ),
    _selector_form_row("fill"),
    _selector_form_row("focus"),
    _selector_form_row("hover"),
    _selector_form_row("press"),
    _selector_form_row("select_option"),
    _selector_form_row("set_checked"),
    _selector_form_row("tap"),
    _selector_form_row("type"),
    _selector_form_row("uncheck"),
    _selector_form_row("get_attribute"),
    _selector_form_row("inner_html"),
    read_row("inner_text"),
    _selector_form_row("input_value"),
    _selector_form_row("is_checked"),
    _selector_form_row("is_disabled"),
    _selector_form_row("is_editable"),
    _selector_form_row("is_enabled"),
    _selector_form_row("is_hidden"),
    _selector_form_row("is_visible"),
    _selector_form_row("text_content"),
    _navigation_row(
        "goto",
        "Navigates the page to url and waits until wait_until.",
        info_entry=True,
    ),
    _navigation_row(
        "reload",
        "Reloads the page and waits until wait_until.",
        info_entry=True,
    ),
    _navigation_row("go_back", "Goes back in the page's history.", info_entry=True),
    _navigation_row(
        "go_forward", "Goes forward in the page's history.", info_entry=True
    ),
    ClassificationRow(
        name="wait_for_load_state",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait until the page reaches the load state. "
            + _HANDLE_WAIT
        ),
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        waits=True,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    ClassificationRow(
        name="wait_for_url",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait until the page URL matches url, a string or "
            "a re.Pattern; a function is not accepted. " + _HANDLE_WAIT
        ),
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        waits=True,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    excluded_row(
        "wait_for_timeout",
        "sleeps inside one call; await a page or element Handle, or asyncio.sleep",
    ),
    ClassificationRow(
        name="aria_snapshot",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.OWN_RESOURCE,
        description=(
            "Reads the page as its accessibility tree: the first read of a page. In "
            "mode='ai', the default here, every node carries a [ref=...] that is a "
            "locator, page.locator('aria-ref=' + ref), reading eN or fNeM, and a ref "
            "is reissued when its element changes; Playwright's own format is "
            "mode='default'. On a large page pass depth= first to see its skeleton."
        ),
        defaults=AI_SNAPSHOT_DEFAULT,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    read_row("title", info_entry=True),
    read_row(
        "content",
        description=(
            "The last resort for reading a page: aria_snapshot() reads its structure "
            "and refs, and page.locator('body').inner_text() its visible text."
        ),
    ),
    _state_row(
        "is_closed",
        "Returns whether this page is closed, as of this page's last operation.",
    ),
    _state_row(
        "url",
        "the page's URL, current as of this page's last operation: every call on "
        "the page, or on a locator of it, refreshes it, and wait_for_url() makes it "
        "current after the page navigates itself.",
    ),
    _state_row(
        "viewport_size",
        "the page's width and height in pixels, or None, current as of this page's "
        "last operation.",
    ),
    _summary_row(
        "console_messages",
        "list[dict[str, str | float]]",
        "Returns the page's console messages as plain dicts with type, text, url "
        "and timestamp, not Playwright's live ConsoleMessage objects; filter is "
        "'since-navigation' (the default) or 'all'.",
    ),
    _summary_row(
        "page_errors",
        "list[dict[str, str]]",
        "Returns the page's uncaught errors as plain dicts with name and message, "
        "not Playwright's live Error objects; filter is 'since-navigation' (the "
        "default) or 'all'.",
    ),
    _summary_row(
        "requests",
        "list[dict[str, str | int | None]]",
        "Returns the page's recent network requests as plain dicts with method, url, "
        "resource_type and status (None until answered), with no headers and no "
        "bodies, not Playwright's live Request objects.",
    ),
    ClassificationRow(
        name="screenshot",
        kind=LocatorMemberKind.SCREENSHOT,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.OWN_RESOURCE,
        description=f"Takes a screenshot of the page, {SAVED_SCREENSHOT}",
        adapter=ResultAdapter.SAVED_FILE,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    ClassificationRow(
        name="evaluate",
        kind=LocatorMemberKind.SCRIPT,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        description=(
            "Evaluates a JavaScript expression in the page and returns the JSON value "
            "it produces as a Python value, not a JSON-encoded string. A str result "
            f"over {BROWSER_READ_CHAR_BUDGET} characters is passed through unchanged. "
            "A list or dict result whose JSON encoding is over "
            f"{BROWSER_READ_CHAR_BUDGET} characters raises."
        ),
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    _page_action_row("bring_to_front"),
    _page_action_row("emulate_media"),
    _page_action_row("set_viewport_size"),
    _page_action_row("clear_console_messages"),
    _page_action_row("clear_page_errors"),
    ClassificationRow(
        name="close",
        kind=LocatorMemberKind.PAGE_ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.OWN_RESOURCE,
        description=(
            "Closes this page without ending the session; is_closed() is then True "
            f"and session.pages no longer lists it. {_CLOSE_STATUS}"
        ),
        adapter=ResultAdapter.CONTROL_STATUS,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    # Live objects.
    excluded_row("clock", LIVE_OBJECT),
    excluded_row("context", "returns the session, which the Agent already holds"),
    excluded_row("evaluate_handle", LIVE_OBJECT),
    excluded_row("frame", f"{LIVE_OBJECT}; {_FRAME_ROUTE}"),
    excluded_row("frames", f"{LIVE_OBJECT}; {_FRAME_ROUTE}"),
    excluded_row("main_frame", f"{LIVE_OBJECT}; {_FRAME_ROUTE}"),
    excluded_row("opener", f"{LIVE_OBJECT}; read session.pages"),
    excluded_row(
        "query_selector",
        f"{LIVE_OBJECT}; use page.locator(selector)",
    ),
    excluded_row(
        "query_selector_all",
        f"{LIVE_OBJECT}; use page.locator(selector).all()",
    ),
    excluded_row("request", LIVE_OBJECT),
    ClassificationRow(
        name="wait_for_function",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait until expression, run in the page, returns a "
            "truthy value, and returns a BrowserWaitHandle immediately. expression "
            "is JavaScript source; a function receives arg. Awaiting the Handle returns the "
            "value as JSON, so return plain data, not a DOM node.\n\npolling is "
            f"milliseconds (default {PAGE_CONDITION_POLLING_MS}, at least "
            f"{PAGE_CONDITION_MIN_POLLING_MS}) or 'raf'. The wait re-runs after "
            "the page navigates, and a throwing expression fails it."
        ),
        replaces_playwright_prose=True,
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        waits=True,
        info_entry=True,
    ),
    excluded_row(
        "wait_for_selector",
        f"{LIVE_OBJECT}; use page.locator(selector).wait_for()",
    ),
    excluded_row("workers", LIVE_OBJECT),
    # Events and callbacks.
    excluded_row("add_locator_handler", CALLBACK),
    excluded_row("expect_console_message", f"{CALLBACK}; read console_messages()"),
    excluded_row("expect_download", CALLBACK),
    excluded_row("expect_event", CALLBACK),
    excluded_row("expect_file_chooser", CALLBACK),
    excluded_row(
        "expect_navigation",
        f"{CALLBACK}; use wait_for_url() or wait_for_load_state()",
    ),
    excluded_row("expect_popup", f"{CALLBACK}; read session.pages"),
    excluded_row("expect_request", f"{CALLBACK}; read requests()"),
    excluded_row("expect_request_finished", f"{CALLBACK}; read requests()"),
    excluded_row("expect_response", f"{CALLBACK}; read requests()"),
    excluded_row("expect_websocket", CALLBACK),
    excluded_row("expect_worker", CALLBACK),
    excluded_row("expose_binding", CALLBACK),
    excluded_row("expose_function", CALLBACK),
    excluded_row("on", CALLBACK),
    excluded_row("once", CALLBACK),
    excluded_row("remove_listener", CALLBACK),
    excluded_row("remove_locator_handler", CALLBACK),
    _event_wait_row(),
    # A new authority.
    excluded_row(
        "add_init_script",
        _NEW_AUTHORITY.format(what="it injects a script into every later document"),
    ),
    excluded_row(
        "add_script_tag",
        _NEW_AUTHORITY.format(what="it injects a script into the page"),
    ),
    excluded_row(
        "add_style_tag",
        _NEW_AUTHORITY.format(what="it injects a stylesheet into the page"),
    ),
    excluded_row(
        "local_storage",
        _NEW_AUTHORITY.format(what="it reads and writes the page's stored data"),
    ),
    excluded_row(
        "pdf", _NEW_AUTHORITY.format(what="it writes a document from the page")
    ),
    excluded_row(
        "route",
        _NEW_AUTHORITY.format(what="it intercepts and answers the page's requests"),
    ),
    excluded_row(
        "route_from_har",
        _NEW_AUTHORITY.format(what="it answers the page's requests from a file"),
    ),
    excluded_row(
        "route_web_socket",
        _NEW_AUTHORITY.format(what="it intercepts the page's web sockets"),
    ),
    excluded_row(
        "screencast",
        _NEW_AUTHORITY.format(what="it records the page to a file"),
    ),
    excluded_row(
        "session_storage",
        _NEW_AUTHORITY.format(what="it reads and writes the page's stored data"),
    ),
    excluded_row(
        "set_content",
        _NEW_AUTHORITY.format(what="it replaces the page's document with markup"),
    ),
    excluded_row(
        "set_extra_http_headers",
        _NEW_AUTHORITY.format(what="it adds headers, which can carry credentials"),
    ),
    excluded_row(
        "set_input_files",
        _NEW_AUTHORITY.format(what="it reads files from the Host"),
    ),
    excluded_row("unroute", _NEW_AUTHORITY.format(what="it undoes a route")),
    excluded_row("unroute_all", _NEW_AUTHORITY.format(what="it undoes every route")),
    excluded_row(
        "video",
        _NEW_AUTHORITY.format(what="it records the page to a file"),
    ),
    # Selector-form scripts.
    excluded_row(
        "eval_on_selector",
        "runs a script over a selector; use page.locator(selector).evaluate(...)",
    ),
    excluded_row(
        "eval_on_selector_all",
        "runs a script over a selector; use page.locator(selector).evaluate_all(...)",
    ),
    # Timeouts are bounded per call.
    excluded_row(
        "set_default_timeout",
        "sets a default that would outlast this code; a direct call waits at "
        f"most {IN_STEP_BOUND_MS} ms, and a longer wait is a durable Handle",
    ),
    excluded_row(
        "set_default_navigation_timeout",
        "sets a default that would outlast this code; a direct call waits at "
        f"most {IN_STEP_BOUND_MS} ms, and a longer wait is a durable Handle",
    ),
    # Debugging aids.
    excluded_row(
        "cancel_pick_locator", "is an interactive debugging aid, which has no Agent use"
    ),
    excluded_row(
        "hide_highlight", "removes a debugging overlay this surface never paints"
    ),
    excluded_row("pause", "opens the interactive inspector, which no Agent can drive"),
    excluded_row(
        "pick_locator", "is an interactive debugging aid, which has no Agent use"
    ),
    excluded_row("request_gc", "is a debugging aid, which has no Agent use"),
    # Input devices.
    ClassificationRow(
        name="keyboard",
        kind=LocatorMemberKind.HANDLE_ATTRIBUTE,
        description="The page-bound keyboard input Handle; reading it is local.",
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        replaces_playwright_prose=True,
    ),
    ClassificationRow(
        name="mouse",
        kind=LocatorMemberKind.HANDLE_ATTRIBUTE,
        description="The page-bound mouse input Handle; reading it is local.",
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        replaces_playwright_prose=True,
    ),
    ClassificationRow(
        name="touchscreen",
        kind=LocatorMemberKind.HANDLE_ATTRIBUTE,
        description="The page-bound touchscreen input Handle; reading it is local.",
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        replaces_playwright_prose=True,
    ),
)


_SESSION_AUTHORITY = "grants an authority this surface does not give the Agent: {what}"

SESSION_CLASSIFICATION: tuple[ClassificationRow, ...] = (
    ClassificationRow(
        name="new_page",
        kind=LocatorMemberKind.PAGE_ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.OWN_RESOURCE,
        description=(
            "Opens a blank page in this session and returns its PageHandle. It takes "
            "no URL: call page.goto(url) next."
        ),
        adapter=ResultAdapter.PAGE_HANDLE,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    ClassificationRow(
        name="close",
        kind=LocatorMemberKind.PAGE_ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.OWN_RESOURCE,
        description=(
            f"Closes this browser process and every page under it. {_CLOSE_STATUS}"
        ),
        withheld=("reason",),
        adapter=ResultAdapter.CONTROL_STATUS,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    _state_row(
        "pages",
        "the live pages of this session, as PageHandles, current as of this "
        "session's last operation: every call on one of its pages refreshes it.",
    ),
    excluded_row(
        "add_cookies", _SESSION_AUTHORITY.format(what="it writes credentials")
    ),
    excluded_row(
        "add_init_script",
        _SESSION_AUTHORITY.format(what="it injects a script into every document"),
    ),
    excluded_row("background_pages", LIVE_OBJECT),
    excluded_row("browser", LIVE_OBJECT),
    excluded_row(
        "clear_cookies", _SESSION_AUTHORITY.format(what="it changes credentials")
    ),
    excluded_row(
        "clear_permissions",
        _SESSION_AUTHORITY.format(what="it changes the permissions pages hold"),
    ),
    excluded_row("clock", LIVE_OBJECT),
    excluded_row("cookies", _SESSION_AUTHORITY.format(what="it reads credentials")),
    excluded_row("credentials", LIVE_OBJECT),
    excluded_row("debugger", LIVE_OBJECT),
    excluded_row("expect_console_message", CALLBACK),
    excluded_row("expect_event", CALLBACK),
    excluded_row("expect_page", f"{CALLBACK}; read session.pages"),
    excluded_row("expose_binding", CALLBACK),
    excluded_row("expose_function", CALLBACK),
    excluded_row(
        "grant_permissions",
        _SESSION_AUTHORITY.format(what="it grants pages device permissions"),
    ),
    excluded_row(
        "is_closed", "is answered by the session's own state: it is open until close()"
    ),
    excluded_row("new_cdp_session", LIVE_OBJECT),
    excluded_row("on", CALLBACK),
    excluded_row("once", CALLBACK),
    excluded_row("remove_listener", CALLBACK),
    excluded_row("request", LIVE_OBJECT),
    excluded_row(
        "route",
        _SESSION_AUTHORITY.format(what="it intercepts and answers requests"),
    ),
    excluded_row(
        "route_from_har",
        _SESSION_AUTHORITY.format(what="it answers requests from a file"),
    ),
    excluded_row(
        "route_web_socket",
        _SESSION_AUTHORITY.format(what="it intercepts web sockets"),
    ),
    excluded_row("service_workers", LIVE_OBJECT),
    excluded_row(
        "set_default_navigation_timeout",
        "sets a default that would outlast this code; every call takes its own timeout",
    ),
    excluded_row(
        "set_default_timeout",
        "sets a default that would outlast this code; every call takes its own timeout",
    ),
    excluded_row(
        "set_extra_http_headers",
        _SESSION_AUTHORITY.format(what="it adds headers, which can carry credentials"),
    ),
    excluded_row(
        "set_geolocation",
        _SESSION_AUTHORITY.format(what="it reports a location to pages"),
    ),
    excluded_row(
        "set_offline",
        _SESSION_AUTHORITY.format(what="it changes the network every page sees"),
    ),
    excluded_row(
        "set_storage_state",
        _SESSION_AUTHORITY.format(what="it writes credentials and stored data"),
    ),
    excluded_row(
        "storage_state",
        _SESSION_AUTHORITY.format(what="it reads credentials and stored data"),
    ),
    excluded_row("tracing", LIVE_OBJECT),
    excluded_row("unroute", _SESSION_AUTHORITY.format(what="it undoes a route")),
    excluded_row(
        "unroute_all", _SESSION_AUTHORITY.format(what="it undoes every route")
    ),
    excluded_row("wait_for_event", CALLBACK),
)
