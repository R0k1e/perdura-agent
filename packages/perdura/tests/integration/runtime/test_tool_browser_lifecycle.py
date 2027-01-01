"""Public browser Handle behavior observed from Agent programs.

Scenarios: TOOL-BROWSER-001-PUBLIC-AND-DURABLE-LIFECYCLE,
BROWSER-TIMEOUT-001 to -005 (a browser call that cannot finish fails inside the
Step, with Playwright's own message, before the Step's compute deadline),
BROWSER-PIN-006-THE-AGENT-SEES-THE-PINNED-SIGNATURES (the parameters the pinned
Playwright release declares reach the Host with Playwright's own semantics), the
page and locator condition waits of a-page-condition-wait-is-a-durable-handle,
the BROWSER-PW-* scenarios of the-browser-surface-follows-playwright
(Playwright milliseconds, the in-Step timeout refusal, chain attributes, markup
reads), and the browser scenarios of a-browser-wait-delivers-its-result (a
wait's result, its origin and held_at_start delivered in its readiness,
Playwright's default timeout).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import httpx
import pytest
import yaml
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.context_view import ContextView, view_context
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_client,
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_steps,
    test_operator_http,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
    written_report_turn,
)
from helpers.recorded_step import RecordedStep
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    execute_agent_program,
    json_field,
    json_object,
    observed_once,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpRequestHead,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.execution.syscall_budget import MIN_SECONDS
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission_refusal import DeniedPermissionRefusal
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.api.http.deps import HostServerState
from perdura.contracts.dashboard.code_runs import DashboardOperationRecordView
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.syscall.messages import SYSCALL_EXECUTION_STARTED
from perdura.plugins.builtin.browser.browser_results import BROWSER_READ_CHAR_BUDGET
from perdura.plugins.builtin.browser.operation_budget import IN_STEP_BOUND_MS
from perdura.primitive.identities import ContextId, OperationId
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    OBSERVATION_TEXT_CHAR_LIMIT,
)
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextLifecycle,
    IdempotencyKey,
    MessageRequest,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from playwright.async_api import Browser
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


async def _wait_for_stored_state(
    store_root: Path,
    context_id: ContextId,
    predicate: Callable[[ContextView], bool],
    *,
    what: str,
) -> ContextView:
    """Poll the stored Context state, history included, until it holds."""

    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            state = await read_test_context_state(store_root, context_id)
            if predicate(state):
                return state
            # product-budget: polling interval inside the shared observation budget
            await anyio.sleep(0.2)
    raise AssertionError(
        f"stored state never reached {what} within "
        f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s"
    )


def _settled_count(state: ContextView) -> int:
    return len(state.code_run_ends)


def _settlement(state: ContextView, index: int) -> CodeRunSettlement:
    """The settlement of the Context's `index`th CodeRun, in submission order."""

    settled = state.code_run_end(state.code_runs[index].code_run_id)
    assert settled is not None, index
    return settled


def _idle(state: ContextView) -> bool:
    """No inference is active and none waits to start."""

    return state.active_inference is None and not state.open_code_runs


async def _run_steps(store_root: Path, run: RunOutcome):
    return await read_test_context_steps(store_root, ContextId(run.context_id))


def _recorded_calls(steps: list[RecordedStep]) -> list[DashboardOperationRecordView]:
    """Check the operation links and return the calls in their own order."""

    records = [item for step in steps for item in step.tool_calls]
    calls = [item for item in records if item.tool_call]
    parents = {call.operation_id: call for call in calls}
    for operation in records:
        if not operation.tool_call and operation.name.startswith("browser."):
            assert operation.parent_operation_id is not None
            parent = parents[operation.parent_operation_id]
            assert parent.name == operation.name
    return calls


_PAGE_BODY = (
    b"<html><head><title>Lane Browser Fixture</title></head><body><main>"
    b"<h1 id='title'>Browser Fixture</h1>"
    b"<form><label for='q'>Query</label>"
    b"<input name='q' id='q' data-testid='query'/>"
    b"<button id='go' type='button'>Go</button></form>"
    b"<p id='status'>idle</p>"
    b"<script>document.getElementById('go').addEventListener('click',"
    b" function(){document.getElementById('status').textContent = 'clicked';});</script>"
    b"</main></body></html>"
)

# A page whose buttons appear on the Agent's schedule: `appear(id, label, ms)`
# adds one button `ms` after the call, and `clicks` lists, in order, the ids
# whose click handler ran.
_BUDGET_PAGE_BODY = (
    b"<html><head><title>Budget Fixture</title></head><body><main>"
    b"<p id='status'>idle</p>"
    b"<script>window.clicks = [];"
    b"window.appear = function(id, label, ms) {"
    b" setTimeout(function() {"
    b"  var button = document.createElement('button');"
    b"  button.textContent = label;"
    b"  button.addEventListener('click', function() { window.clicks.push(id); });"
    b"  document.querySelector('main').appendChild(button);"
    b" }, ms);"
    b"};</script></main></body></html>"
)

_WAIT_PAGE_BODY = (
    b"<html><head><title>Wait Fixture</title></head><body><main>"
    b"<p id='status'>waiting</p>"
    b"<script>setTimeout(function(){"
    b"var late = document.createElement('p'); late.id = 'late';"
    b"late.textContent = 'ready'; document.querySelector('main').appendChild(late);"
    b"}, 250);"
    b"setTimeout(function(){ location.reload(); }, 750);</script>"
    b"</main></body></html>"
)

# The snapshot fixture: a heading, a semantic button, a role-less `div` that is
# clickable only by its `cursor: pointer` and `onclick`, and an iframe holding a
# button. Every handler appends to `window.clicks` of the top document, so a
# click inside the iframe is observable from the page.
_SNAPSHOT_PAGE_BODY = (
    b"<html><head><title>Snapshot Fixture</title></head><body><main>"
    b"<h1>Snapshot Fixture</h1>"
    b"<button type='button' onclick=\"window.clicks.push('go')\">Go</button>"
    b"<div style='cursor:pointer' onclick=\"window.clicks.push('card')\">Card</div>"
    b"<iframe src='/inner.html' title='Inner frame'></iframe>"
    b"<script>window.clicks = [];</script>"
    b"</main></body></html>"
)
_SNAPSHOT_INNER_BODY = (
    b"<html><body><button type='button' "
    b"onclick=\"parent.clicks.push('inner')\">Inner</button></body></html>"
)

# A page whose snapshot text is longer than one Mailbox item shows whole.
_BIG_PAGE_BODY = (
    b"<html><head><title>Big Fixture</title></head><body>"
    b"<main data-short='ok' data-note='"
    + b"note " * 1200
    + b"'>"
    + b"".join(b"<button>Item %04d</button>" % index for index in range(2500))
    + b"</main></body></html>"
)

# A page whose content changes without a reload: `Add` appends a third item
# two seconds after the click, `rerender(ms)` replaces `#status` with a new
# element and later sets that element's text to `done`, and a reload after
# `sessionStorage.reloaded` is set renders `#after`.
_CONDITION_PAGE_BODY = (
    b"<html><head><title>Condition Fixture</title></head><body><main>"
    b"<ul id='items'><li>a</li><li>b</li></ul>"
    b"<button id='add' type='button'>Add</button>"
    b"<p id='status'>old</p>"
    b"<script>"
    b"document.getElementById('add').addEventListener('click', function() {"
    b" setTimeout(function() {"
    b"  var item = document.createElement('li'); item.textContent = 'c';"
    b"  document.getElementById('items').appendChild(item);"
    b" }, 2000);"
    b"});"
    b"window.rerender = function(ms) {"
    b" setTimeout(function() {"
    b"  var status = document.createElement('p'); status.id = 'status';"
    b"  status.textContent = 'rendering';"
    b"  document.getElementById('status').replaceWith(status);"
    b"  setTimeout(function() { status.textContent = 'done'; }, ms);"
    b" }, ms);"
    b"};"
    b"if (sessionStorage.getItem('reloaded')) {"
    b" var after = document.createElement('p'); after.id = 'after';"
    b" after.textContent = 'after reload';"
    b" document.querySelector('main').appendChild(after);"
    b"}"
    b"</script></main></body></html>"
)

# a-browser-wait-delivers-its-result: every durable wait kind is started and
# left unread, so each readiness is the one delivery of its result. The waits
# on `held.html` meet a condition that already holds or one `makeLate()` makes
# true later; the `slow.html` page is still loading when its load wait starts.
# Step A waits inside itself, in the page, until every wait it expects to end
# has ended, so the readinesses are committed before it parks; a readiness that
# still lands later is read from the Step after, since each is delivered once.
_HELD_PAGE_BODY = (
    b"<html><head><title>Held Fixture</title></head><body><main>"
    b"<p id='ready'>ready</p>"
    b"<script>window.makeLate = function() {"
    b" var late = document.createElement('p'); late.id = 'late';"
    b" late.textContent = 'late'; document.querySelector('main').appendChild(late);"
    b" window.late = 'late value'; location.hash = 'later';"
    b"};</script></main></body></html>"
)
_SLOW_PAGE_BODY = b"<html><body><img src='/slow-image'></body></html>"

_FIXTURE_PAGES = {
    "/budget.html": _BUDGET_PAGE_BODY,
    "/condition.html": _CONDITION_PAGE_BODY,
    "/wait.html": _WAIT_PAGE_BODY,
    "/snapshot.html": _SNAPSHOT_PAGE_BODY,
    "/inner.html": _SNAPSHOT_INNER_BODY,
    "/big.html": _BIG_PAGE_BODY,
    "/held.html": _HELD_PAGE_BODY,
    "/slow.html": _SLOW_PAGE_BODY,
}


class _PageFixture:
    def __init__(self) -> None:
        self.request_paths: list[str] = []
        request_paths = self.request_paths
        self._release_hung_requests = threading.Event()
        release_hung_requests = self._release_hung_requests
        self._release_slow_image = threading.Event()
        release_slow_image = self._release_slow_image
        self.waits_settled = threading.Event()
        waits_settled = self.waits_settled

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                request_paths.append(path)
                if path == "/hang":
                    # A URL that never answers: the request is held open until
                    # the fixture closes.
                    release_hung_requests.wait(
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                    return
                if path == "/slow-image":
                    # Keep loading until both durable listeners have started.
                    release_slow_image.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                if path == "/release-slow-image":
                    release_slow_image.set()
                if path == "/waits-settled":
                    waits_settled.wait()
                body = _FIXTURE_PAGES.get(path, _PAGE_BODY)
                content_type = (
                    "application/json"
                    if path.endswith(".json")
                    else "text/html; charset=utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        # This is an external origin, not a service in a Task session loopback.
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _PageFixture:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._release_hung_requests.set()
        self._release_slow_image.set()
        self.waits_settled.set()
        self._server.shutdown()
        self._server.server_close()


# KEEP: session and page resume is the next Step; collapse only the return-only follower.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed prepared-browser navigation and DOM probes; interpolation supplies only the local fixture port, with no dependency installation.",
)
def _browser_open_program(port: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Executing the requested step.",
        f"""page_url = "http://0.0.0.0:{port}/page.html"
report = None
session = await browser.create()
page = await session.new_page()
initial_page_url = page.url
def failure(exc):
    return {{"rejected": True, "type": type(exc).__name__, "message": str(exc)[:200]}}

try:
    blank_navigation = {{"rejected": False, "value": await page.goto("about:blank")}}
except Exception as exc:
    blank_navigation = failure(exc)
url_after_refusal = page.url
back_without_history = await page.go_back()
goto_result = await page.goto(page_url)
created_state = await session.state()
page_state = await page.state()
first_url = page.url
title_text = await page.locator("#title").text_content()
matched = await page.locator("#title").count() == 1
labeled = await page.get_by_label("Query").count() == 1
tested = await page.get_by_test_id("query").count() == 1
mutation = {{"rejected": False}}
snap = await page.aria_snapshot(mode="ai")
snapshot_lists_go = 'button "Go"' in snap
try:
    await page.get_by_label("Query").fill("hello")
    await page.get_by_role("button", name="Go").click()
except BaseException as exc:
    mutation = failure(exc)
await page.locator("#status").wait_for()
status_text = await page.locator("#status").text_content()""",
    )


_BROWSER_RELEASE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """report = None
def failure(exc):
    return {"rejected": True, "type": type(exc).__name__, "message": str(exc)[:200]}

resumed_state = await session.state()
resumed_page_state = await page.state()
resumed_url = page.url
resumed_title = await page.locator("#title").text_content()
page_close_result = await page.close()
try:
    page_second_close = {"rejected": False, "value": await page.close()}
except BaseException as exc:
    page_second_close = failure(exc)
closed_page_state = await page.state()
session_after_page_close = await session.state()
page2 = await session.new_page()
await page2.goto(page_url)
page2_url = page2.url
reload_result = await page2.reload()
other_url = page_url.replace("/page.html", "/held.html")
await page2.goto(other_url)
back_result = await page2.go_back()
forward_result = await page2.go_forward()
import os
from pathlib import Path

def saved(path):
    with open(path, "rb") as image:
        head = image.read(4).hex()
    return {"rejected": False, "path": path, "head": head}

shots = {}
for shot_name, take in (
    ("default", lambda: page2.screenshot()),
    ("relative_jpeg", lambda: page2.screenshot(path="shots/page.jpg")),
    (
        "absolute_element_png",
        lambda: page2.locator("#ready").screenshot(
            path=os.path.join(str(me.agentdir), "element.png")
        ),
    ),
    ("typed", lambda: page2.screenshot(path="typed.bin", type="png")),
    (
        "pathlib_path",
        lambda: page2.screenshot(path=Path(str(me.agentdir)) / "as_path.webp"),
    ),
    ("unsupported_suffix", lambda: page2.screenshot(path="page.gif")),
    ("unwritable", lambda: page2.screenshot(path="/perdura-refused/page.png")),
):
    try:
        shots[shot_name] = saved(await take())
    except BaseException as exc:
        shots[shot_name] = failure(exc)
shot_roots = {"workspace": str(me.workspace), "agentdir": str(me.agentdir)}
session_close_result = await session.close()
closed_session_state = await session.state()
try:
    second_close = {"rejected": False, "value": await session.close()}
except BaseException as exc:
    second_close = failure(exc)
state_after_second_close = await session.state()
try:
    title_after_release = await page2.title()
    use_after_release = {"rejected": False, "value": str(title_after_release)}
except BaseException as exc:
    use_after_release = failure(exc)
state_after_release_use = await session.state()
report = {
    "created_state": str(created_state["session"]),
    "first_url": str(first_url),
    "title_text": str(title_text),
    "matched": str(matched),
    "labeled": str(labeled),
    "tested": str(tested),
    "status_text": str(status_text),
    "mutation": mutation,
    "snapshot_lists_go": str(snapshot_lists_go),
    "resumed_state": str(resumed_state["session"]),
    "resumed_url": str(resumed_url),
    "resumed_title": str(resumed_title),
    "closed_page_state": str(closed_page_state["session"]),
    "session_after_page_close": str(session_after_page_close["session"]),
    "page2_url": str(page2_url),
    "closed_state": str(closed_session_state["session"]),
    "second_close": second_close,
    "state_after_second_close": str(state_after_second_close["session"]),
    "use_after_release": use_after_release,
    "state_after_release_use": str(state_after_release_use["session"]),
    "page_url": page_url,
    "other_url": other_url,
    "initial_page_url": initial_page_url,
    "blank_navigation": blank_navigation,
    "url_after_refusal": url_after_refusal,
    "back_without_history": back_without_history,
    "goto_result": goto_result,
    "reload_result": reload_result,
    "back_result": back_result,
    "forward_result": forward_result,
    "session_close_result": session_close_result,
    "page_close_result": page_close_result,
    "page_second_close": page_second_close,
    "shots": shots,
    "shot_roots": shot_roots,
}
""",
)

# KEEP: next-Step mailbox or next Provider prompt is the unique assertion
# (snapshot fold, pinned screenshot).
_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the report the previous CodeRun observed.",
    written_report_return("report"),
)

_MET_WAIT_LIMIT_MS = int(RUNTIME_OBSERVATION_BUDGET_SECONDS * 1000)
"""The limit of a wait whose condition the program itself makes true later.

Without one the wait ends at the native default of a few seconds, which the calls
between its start and that later moment can take on a busy machine. The default
and the floor are judged on waits of their own.
"""


# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
def _browser_wait_program(port: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Starting durable browser waits.",
        f"""page_url = "http://0.0.0.0:{port}/wait.html"
session = await browser.create()
page = await session.new_page()
await page.goto(page_url)
page_event = await page.wait_for_event("load", timeout={_MET_WAIT_LIMIT_MS}).handle()
dom_change = await page.locator("#late").wait_for(
    state="visible", timeout={_MET_WAIT_LIMIT_MS}
).handle()
wait_handle_types = [type(item).__name__ for item in [page_event, dom_change]]
None""",
    )


_BROWSER_WAIT_COLLECT_PROGRAM = execute_python_turn(
    "Collecting durable browser wait results.",
    """event_result = await page_event
dom_result = await dom_change
try:
    await page.wait_for_event("load", predicate=lambda value: True)
    callback_refusal = {"rejected": False}
except BaseException as exc:
    callback_refusal = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
report = {
    "wait_handle_types": wait_handle_types,
    "event_result": event_result,
    "dom_result": dom_result,
    "callback_refusal": callback_refusal,
}
await scenario_work.complete()
"""
    + written_report_return("report"),
)


async def _browser_wait_facet(
    client: Client, store_root: Path, port: int
) -> JsonObject:
    run = await execute_agent_program(
        client,
        "exercise durable browser event and DOM waits",
    )
    return await read_written_json_object(
        store_root,
        ContextId(run.context_id),
        context="browser wait run output",
    )


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_public_browser_event_and_dom_waits_use_handle_ready_and_work_wait(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "wait")

    assert report["wait_handle_types"] == ["BrowserWaitHandle", "BrowserWaitHandle"]
    # An event wait is not a condition wait, so nothing held at its start.
    assert report["event_result"] == {
        "wait_kind": "page_event",
        "value": None,
        "held_at_start": None,
    }
    dom_result = json_field(report, "dom_result", context="browser wait")
    assert dom_result["wait_kind"] == "locator_state"
    assert dom_result["value"] is None
    assert isinstance(dom_result["held_at_start"], bool)
    callback_refusal = json_field(report, "callback_refusal", context="browser wait")
    assert callback_refusal["rejected"] is True


# PAGE- and LOCATOR-CONDITION-WAIT-IS-A-HANDLE, CONDITION-WAIT-RETURNS-NO-LIVE-
# OBJECT, CONDITION-WAIT-POLLING and CONDITION-WAIT-SURVIVES-NAVIGATION: both
# condition waits started from Agent code and awaited in the next Step. The through-case clicks `Add` on the page its
# wait is pending on, so the third item exists only if that click ran while
# the wait was pending.
# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
def _condition_wait_program(port: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Starting condition waits on a page whose content changes by itself.",
        f"""page_url = "http://0.0.0.0:{port}/condition.html"
report = None
session = await browser.create()
page = await session.new_page()
await page.goto(page_url)
items_wait = await page.wait_for_function(
    '(n) => document.querySelectorAll("li").length > n'
    ' && [...document.querySelectorAll("li")].map(e => e.textContent)',
    arg=2,
    timeout={_MET_WAIT_LIMIT_MS},
).handle()
await page.get_by_role("button", name="Add").click()
status_wait = await page.locator("#status").wait_for_function(
    "(el, want) => el.textContent === want",
    arg="done",
    timeout={_MET_WAIT_LIMIT_MS},
).handle()
await page.evaluate("window.rerender(300)")
condition_handle_types = [type(item).__name__ for item in [items_wait, status_wait]]
None""",
    )


# KEEP: named_wake — the failure waits park; the next Provider turn is a new Step.
_CONDITION_FAILURES_PROGRAM = execute_python_turn(
    "Reading the woken waits, then reloading and starting ones that fail.",
    f"""def failure(exc):
    return {{"rejected": True, "type": type(exc).__name__, "message": str(exc)[:400]}}

items_result = await items_wait
status_result = await status_wait
watch = await session.new_page()
await watch.goto(page_url)
reload_wait = await watch.wait_for_function(
    '() => {{ const after = document.querySelector("#after");'
    ' return after && after.textContent; }}',
    polling=100,
    timeout={_MET_WAIT_LIMIT_MS},
).handle()
await watch.evaluate("sessionStorage.setItem('reloaded', '1')")
await watch.reload()
node_wait = page.wait_for_function("() => document.body")
oversized_wait = page.wait_for_function(
    "(n) => Array.from({{length: n}}, (_, i) => i)", arg={BROWSER_READ_CHAR_BUDGET}
)
throwing_wait = page.wait_for_function("() => null.missing")
raf_wait = page.wait_for_function("() => 'painted'", polling="raf")
refusals = {{}}
for name, options in [
    ("polling_below_100", {{"polling": 50}}),
    ("polling_word", {{"polling": "mutation"}}),
]:
    try:
        await page.wait_for_function("() => true", **options)
        refusals[name] = {{"rejected": False}}
    except BaseException as exc:
        refusals[name] = failure(exc)
None""",
)

_CONDITION_REPORT_PROGRAM = execute_python_turn(
    "Reading how each condition wait ended.",
    """def failure(exc):
    return {"rejected": True, "type": type(exc).__name__, "message": str(exc)[:400]}

async def outcome(handle):
    try:
        return {"rejected": False, "value": await handle}
    except BaseException as exc:
        return failure(exc)

report = {
    "condition_handle_types": condition_handle_types,
    "items_result": items_result,
    "status_result": status_result,
    "reload_result": await reload_wait,
    "raf_result": await raf_wait,
    "node_outcome": await outcome(node_wait),
    "oversized_outcome": await outcome(oversized_wait),
    "throwing_outcome": await outcome(throwing_wait),
    "refusals": refusals,
}
await scenario_work.complete()
"""
    + written_report_return("report"),
)


async def _condition_wait_facet(
    client: Client, store_root: Path, port: int
) -> JsonObject:
    run = await execute_agent_program(
        client,
        "watch a live page with condition waits",
    )
    return await read_written_json_object(
        store_root,
        ContextId(run.context_id),
        context="browser condition wait run output",
    )


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_a_page_condition_wait_wakes_its_owner_with_the_value_that_met_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "condition")

    assert report["condition_handle_types"] == [
        "BrowserWaitHandle",
        "BrowserWaitHandle",
    ]
    # The third item is appended only by the click made while the wait was
    # pending on the same page, so the wait held no page lock.
    assert report["items_result"] == {
        "wait_kind": "page_function",
        "value": ["a", "b", "c"],
        "held_at_start": False,
    }


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_a_locator_condition_wait_survives_a_re_render_and_carries_no_value(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "condition")

    assert report["status_result"] == {
        "wait_kind": "locator_function",
        "value": None,
        "held_at_start": False,
    }


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_a_page_condition_wait_re_runs_in_the_document_a_reload_makes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "condition")

    assert report["reload_result"] == {
        "wait_kind": "page_function",
        "value": "after reload",
        "held_at_start": False,
    }


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_a_page_condition_value_that_is_not_bounded_json_fails_the_wait(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "condition")

    node = json_field(report, "node_outcome", context="condition wait")
    oversized = json_field(report, "oversized_outcome", context="condition wait")
    throwing = json_field(report, "throwing_outcome", context="condition wait")
    for failed in (node, oversized, throwing):
        assert failed["rejected"] is True, failed
    assert "JSON" in str(node["message"])
    assert str(BROWSER_READ_CHAR_BUDGET) in str(oversized["message"])
    assert "missing" in str(throwing["message"])


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_page_condition_polling_is_raf_or_at_least_100_ms(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_waits(module_temp_root, monkeypatch, "condition")

    assert report["raf_result"] == {
        "wait_kind": "page_function",
        "value": "painted",
        "held_at_start": True,
    }
    refusals = json_field(report, "refusals", context="condition wait")
    for name in ("polling_below_100", "polling_word"):
        refusal = json_field(refusals, name, context="condition wait refusals")
        assert refusal["rejected"] is True, (name, refusal)


# The started waits settle on their own; a later CodeRun reads each of them.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed prepared-browser wait, settlement-barrier and session-close calls. The sole interpolation is the local integer port inside quoted HTTP URLs; no caller code, dependency installation or launch environment is supplied.",
)
def _delivered_waits_program(port: int):
    return execute_python_turn(
        "Starting every durable wait kind and reading none of them.",
        f"""import asyncio

# A later program can start while this one still runs: it waits on these.
waits_started = asyncio.Event()
waits_read = asyncio.Event()
page_url = "http://0.0.0.0:{port}/held.html"
session = await browser.create()
page = await session.new_page()
await page.goto(page_url)
waits = {{}}
met_within = {_MET_WAIT_LIMIT_MS}
waits["load"] = await page.wait_for_load_state(timeout=met_within).handle()
waits["short_timeout"] = await page.locator("#never").wait_for(timeout=300).handle()
waits["ready_function"] = await page.wait_for_function("() => document.querySelector('#ready') !== null", timeout=met_within).handle()
waits["ready_locator_function"] = await page.locator("#ready").wait_for_function("(el) => el.textContent === 'ready'", timeout=met_within).handle()
waits["ready_visible"] = await page.locator("#ready").wait_for(state="visible", timeout=met_within).handle()
waits["url"] = await page.wait_for_url(page_url, timeout=met_within).handle()
waits["late_function"] = await page.wait_for_function("() => window.late", polling=100, timeout=met_within).handle()
waits["late_locator_function"] = await page.locator("#late").wait_for_function("(el) => el.textContent === 'late'", timeout=met_within).handle()
waits["late_visible"] = await page.locator("#late").wait_for(state="visible", timeout=met_within).handle()
waits["later_url"] = await page.wait_for_url("**/held.html#later", timeout=met_within).handle()
slow = await session.new_page()
await slow.goto("http://0.0.0.0:{port}/slow.html", wait_until="commit")
waits["slow_load"] = await slow.wait_for_load_state("load", timeout=met_within).handle()
waits["slow_event"] = await slow.wait_for_event("load", timeout=met_within).handle()
await slow.evaluate("fetch('/release-slow-image').then(response => response.text())")
await page.evaluate("window.makeLate()")
await slow.evaluate(
    "new Promise(r => {{ const done = () => setTimeout(r, 400);"
    " document.readyState === 'complete' ? done() : addEventListener('load', done); }})"
)
await page.evaluate("new Promise(r => setTimeout(r, 400))")
# One evaluate runs under the browser's own short limit, and the waits settle
# when they settle: the page holds the answer and each look at it is short.
await page.evaluate("void fetch('/waits-settled').then(() => {{ window.waitsSettled = true }})")
while not await page.evaluate("window.waitsSettled === true"):
    await asyncio.sleep(0.1)
# Both waits remain pending until their session closes.
waits["zero"] = await page.locator("#never").wait_for(timeout=0).handle()
# Observe the default deadline without leaving its intentionally unsatisfied
# wait alive to wake a new Run after the final report.
waits["default"] = await page.locator("#never").wait_for().handle()
await session.close()
observation_report = {{
    "operations": {{name: str(wait.operation_id) for name, wait in waits.items()}},
}}
waits_started.set()
None""",
    )


_READ_DELIVERED_WAITS_PROGRAM = execute_python_turn(
    "Reading every wait the previous CodeRun started.",
    """await waits_started.wait()
read = {}
for name, wait in waits.items():
    try:
        read[name] = {"value": await wait}
    except BaseException as exc:
        read[name] = {"raised": type(exc).__name__, "message": str(exc)}
observation_report["read"] = read
waits_read.set()""",
)

_CLOSE_AND_RETURN_OBSERVATION_PROGRAM = execute_python_turn(
    "Closing the commitment this scenario opened.",
    """await waits_read.wait()
await scenario_work.cancel()
"""
    + written_report_return("observation_report"),
)

_DELIVERED_WAIT_CALLS = {
    "load": "browser.page.wait_for_load_state",
    "short_timeout": "browser.locator.wait_for",
    "default": "browser.locator.wait_for",
    "zero": "browser.locator.wait_for",
    "ready_function": "browser.page.wait_for_function",
    "ready_locator_function": "browser.locator.wait_for_function",
    "ready_visible": "browser.locator.wait_for",
    "url": "browser.page.wait_for_url",
    "late_function": "browser.page.wait_for_function",
    "late_locator_function": "browser.locator.wait_for_function",
    "late_visible": "browser.locator.wait_for",
    "later_url": "browser.page.wait_for_url",
    "slow_load": "browser.page.wait_for_load_state",
    "slow_event": "browser.page.wait_for_event",
}
"""Each started wait, by the name the program binds it to, and its call."""

_HELD_AT_START = {
    "load": True,
    "ready_function": True,
    "ready_locator_function": True,
    "ready_visible": True,
    "url": True,
    "late_function": False,
    "late_locator_function": False,
    "late_visible": False,
    "later_url": False,
    "slow_load": False,
    "slow_event": None,
}
"""What each succeeded wait's result says about its condition at start."""

_DELIVERED_WAIT_PROGRAM_COUNT = GROUNDED_WORK_PRELUDE_STEPS + 3


async def _delivered_waits_facet(
    client: Client,
    store_root: Path,
    port: int,
    *,
    host: HostServerState,
    waits_settled: threading.Event,
) -> JsonObject:
    created = await create_agent_context(
        client,
        "start every durable browser wait and read none",
    )

    async def release_after_settlement() -> None:
        def expected_waits_settled(current):
            waits = tuple(
                item
                for item in current.operations
                if item.returned_handle
                and str(item.request.name) in _DELIVERED_WAIT_CALLS.values()
            )
            # However each one ended: the tests judge every outcome by its name.
            return len(waits) == len(_DELIVERED_WAIT_CALLS) - 2 and all(
                item.phase is OperationPhase.SETTLED for item in waits
            )

        await wait_for_context_state(
            host,
            context_id=created.context_id,
            predicate=expected_waits_settled,
            what="every wait started before the page asks for them to settle",
        )
        waits_settled.set()

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(release_after_settlement)
            completed = await wait_for_context_completion(
                client, SdkContextId(created.context_id)
            )
            group.cancel_scope.cancel()
    finally:
        waits_settled.set()
    assert isinstance(completed, Success), completed
    run = completed.unwrap()
    assert run.state.status.value in {"idle", "waiting"}, run
    assert run.error is None, run

    report = await read_written_json_object(
        store_root,
        ContextId(run.context_id),
        context="delivered browser waits run output",
    )
    state = await read_test_context_state(store_root, ContextId(run.context_id))
    operations: JsonObject = {}
    for key, operation_id in json_object(
        report["operations"], context="delivered wait operations"
    ).items():
        operation = state.operation(OperationId(str(operation_id)))
        operations[key] = {
            "call": str(operation.request.name),
            "outcome": None if operation.outcome is None else operation.outcome.value,
            "deadline": None
            if operation.deadline_at is None
            # The limit counts from the start, which may follow the request late.
            else round(
                float(operation.deadline_at)
                - _started_at(
                    store_root, ContextId(run.context_id), str(operation.operation_id)
                )
            ),
        }
    return {
        "report": report,
        "operations": operations,
        "step_count": run.step_count,
    }


# Every durable-wait scenario: its Steps and the facet it reads, in the order
# its Run takes them on the one Host the waits observation opens.
_BROWSER_WAIT_SCENARIOS = {
    "wait": (
        lambda port: grounded_programs(
            _browser_wait_program(port), _BROWSER_WAIT_COLLECT_PROGRAM
        ),
        _browser_wait_facet,
    ),
    "condition": (
        lambda port: grounded_programs(
            _condition_wait_program(port),
            _CONDITION_FAILURES_PROGRAM,
            _CONDITION_REPORT_PROGRAM,
        ),
        _condition_wait_facet,
    ),
    "delivered": (
        lambda port: grounded_programs(
            _delivered_waits_program(port),
            _READ_DELIVERED_WAITS_PROGRAM,
            _CLOSE_AND_RETURN_OBSERVATION_PROGRAM,
        ),
        None,
    ),
}


async def _browser_waits_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """Each durable-wait scenario's facet, from one Run each on one Host."""

    store_root = module_temp_root / "browser-waits" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        async with scripted_inference(
            store_root,
            monkeypatch,
            tuple(
                program
                for programs, _facet in _BROWSER_WAIT_SCENARIOS.values()
                for program in programs(fixture.port)
            ),
        ):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                host = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with (
                    Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client,
                    httpx.AsyncClient(
                        transport=transport,
                        base_url="http://perdura.test",
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as operator,
                ):
                    marker = test_operator_http.set(operator)
                    try:
                        observed: JsonObject = {}
                        for name, (_programs, facet) in _BROWSER_WAIT_SCENARIOS.items():
                            if facet is None:
                                observed[name] = await _delivered_waits_facet(
                                    client,
                                    store_root,
                                    fixture.port,
                                    host=host,
                                    waits_settled=fixture.waits_settled,
                                )
                            else:
                                observed[name] = await facet(
                                    client, store_root, fixture.port
                                )
                        return observed
                    finally:
                        test_operator_http.reset(marker)


def _started_at(store_root: Path, context_id: ContextId, operation_id: str) -> float:
    """When the Host recorded that this call's work had started."""

    with closing(
        sqlite3.connect(str(context_store_path(store_root, context_id)))
    ) as connection:
        rows = connection.execute(
            "SELECT occurred_at, data_json FROM message_log WHERE name = ?",
            (str(SYSCALL_EXECUTION_STARTED),),
        ).fetchall()
    (started,) = (
        float(at)
        for at, data in rows
        if json.loads(decode_payload_bytes(data))["operation_id"] == operation_id
    )
    return started


async def _observed_browser_waits(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "browser-waits",
        lambda attempt_root: _browser_waits_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, scenario, context="browser wait scenarios")


def _list(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list), value
    return value


def _mapping(value: object) -> JsonObject:
    return json_object(value, context="browser lifecycle observation")


def _string_list(value: JsonValue) -> list[str]:
    assert isinstance(value, list), value
    assert all(isinstance(item, str) for item in value), value
    return [item for item in value if isinstance(item, str)]


def _wait_operation(observed: JsonObject, name: str) -> JsonObject:
    return _mapping(_mapping(observed["operations"])[name])


def _wait_read(observed: JsonObject, name: str) -> JsonObject:
    report = _mapping(observed["report"])
    return _mapping(_mapping(report["read"])[name])


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_a_discarded_wait_delivers_its_result_naming_its_call(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """READY-DELIVERS-THE-RESULT, READY-NAMES-ITS-CALL, WAIT-FACTORY-RETURNS-AT-ONCE."""

    observed = await _observed_browser_waits(module_temp_root, monkeypatch, "delivered")
    assert observed["step_count"] == _DELIVERED_WAIT_PROGRAM_COUNT
    # Every wait the program started is its own Operation of the call it made.
    assert {
        name: _wait_operation(observed, name)["call"] for name in _DELIVERED_WAIT_CALLS
    } == _DELIVERED_WAIT_CALLS

    for name, held in _HELD_AT_START.items():
        assert _wait_operation(observed, name)["outcome"] == "succeeded", name
        result = _mapping(_wait_read(observed, name)["value"])
        assert result["held_at_start"] is held, (name, result)

    # The page condition's value is the late value, and the slow page's load
    # wait was started, and the next call made, before that page had loaded.
    assert _wait_read(observed, "late_function")["value"] == {
        "wait_kind": "page_function",
        "value": "late value",
        "held_at_start": False,
    }


@pytest.mark.xdist_group("browser-waits")
@pytest.mark.anyio
async def test_an_omitted_wait_timeout_is_the_native_default_and_short_ones_are_raised_to_the_floor(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omitted wait uses Playwright's default, zero waits until close."""

    observed = await _observed_browser_waits(module_temp_root, monkeypatch, "delivered")
    assert _wait_operation(observed, "default")["deadline"] == 30
    assert _wait_operation(observed, "zero")["deadline"] is None

    assert _wait_operation(observed, "short_timeout")["outcome"] == "timed_out"
    timed_out = _wait_read(observed, "short_timeout")
    assert "value" not in timed_out, timed_out
    assert _timeout_named(timed_out["message"]) == MIN_SECONDS

    assert _wait_operation(observed, "zero")["outcome"] == "cancelled"
    unlimited = _wait_read(observed, "zero")
    assert "value" not in unlimited, unlimited

    # Closing the actual session ends this deliberately unsatisfied wait
    # before the report's later CodeRuns; no delayed timeout can start another
    # inference.
    assert _wait_operation(observed, "default")["outcome"] == "cancelled"
    assert "value" not in _wait_read(observed, "default")


async def _browser_lifecycle_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-lifecycle" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                _browser_open_program(fixture.port),
                _BROWSER_RELEASE_PROGRAM,
                # The release Step shows its screenshots, so the report is
                # written by a Step of its own.
                written_report_turn("report"),
            ),
        ) as (client, _inference):
            run = await execute_agent_program(
                client,
                "exercise the public browser lifecycle",
            )

            steps = await _run_steps(store_root, run)
            report = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="browser lifecycle run output",
            )
            recorded_tool_names: list[JsonValue] = [
                name
                for name in sorted(
                    {call.name for step in steps for call in step.tool_calls}
                )
            ]
            return {**report, "recorded_tool_names": recorded_tool_names}


# Each observed_once key is its own xdist_group, declared on the tests that read it.


async def _observed_browser_lifecycle(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-lifecycle",
        lambda attempt_root: _browser_lifecycle_observation(attempt_root, monkeypatch),
    )


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_public_browser_lifecycle_preserves_session_authority_and_release_contracts(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_lifecycle(module_temp_root, monkeypatch)

    assert report["created_state"] == "open"
    assert report["first_url"] == report["page_url"]
    assert report["title_text"] == "Browser Fixture"
    assert report["matched"] is True or report["matched"] == "True"
    assert report["labeled"] is True or report["labeled"] == "True"
    assert report["tested"] is True or report["tested"] == "True"
    assert report["status_text"] == "clicked"
    assert report["snapshot_lists_go"] in {True, "True"}
    mutation = json_field(report, "mutation", context="browser lifecycle")
    assert mutation["rejected"] is False
    assert report["resumed_url"] == report["page_url"]
    assert report["resumed_title"] == "Browser Fixture"

    # The second Agent step restores the handles from the durable checkpoint and
    # still reaches the same live session it opened in the first step.
    assert report["resumed_state"] == "open"
    assert report["resumed_url"] == report["page_url"]

    # Closing the page leaves the session usable: a new tab can still open.
    assert report["closed_page_state"] == "closed"
    assert report["session_after_page_close"] == "open"
    assert report["page2_url"] == report["page_url"]

    # Session close tears the process down; a second close changes nothing.
    assert report["closed_state"] == "closed"
    assert report["state_after_second_close"] == "closed"

    use_after_release = json_field(
        report, "use_after_release", context="browser lifecycle"
    )
    assert use_after_release["rejected"] is True

    assert use_after_release.get("value") != "about:blank"
    assert use_after_release["rejected"] is True

    # No checkpointed page survives the final release: the handle stays done and
    # a later operation cannot recover the page the session was left on.
    assert report["state_after_release_use"] == "closed"
    use_after_release = json_field(
        report, "use_after_release", context="browser lifecycle"
    )
    assert use_after_release.get("value") != report["page_url"]


def _response_facts(url: JsonValue) -> JsonObject:
    """The fixture's answer for `url`, as Playwright's Response states it."""
    return {"url": url, "status": 200, "status_text": "OK", "ok": True}


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_a_navigation_returns_playwrights_response_facts_or_none(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_lifecycle(module_temp_root, monkeypatch)
    assert report["initial_page_url"] == "about:blank"
    assert report["url_after_refusal"] == report["initial_page_url"]
    blank_navigation = json_field(
        report, "blank_navigation", context="browser direct navigation refusal"
    )
    assert blank_navigation["rejected"] is True
    assert blank_navigation["type"] == "OperationFailed"
    # Playwright answers None where no response exists.
    assert report["back_without_history"] is None

    assert report["goto_result"] == _response_facts(report["page_url"])
    assert report["reload_result"] == _response_facts(report["page_url"])
    assert report["back_result"] == _response_facts(report["page_url"])
    assert report["forward_result"] == _response_facts(report["other_url"])


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_a_close_returns_its_status_and_a_second_close_already_ended(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_lifecycle(module_temp_root, monkeypatch)
    closed = control_status(ControlState.CLOSED)
    already_ended = control_status(ControlState.ALREADY_ENDED)
    assert report["page_close_result"] == closed
    assert report["page_second_close"] == {"rejected": False, "value": already_ended}
    assert report["session_close_result"] == closed
    assert report["second_close"] == {"rejected": False, "value": already_ended}


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_a_screenshot_is_saved_at_its_path_by_the_run_or_below_the_contextdir(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_lifecycle(module_temp_root, monkeypatch)
    shots = json_field(report, "shots", context="browser lifecycle")
    roots = json_field(report, "shot_roots", context="browser lifecycle")
    workspace = Path(str(roots["workspace"]))
    contextdir = Path(str(roots["agentdir"]))
    png, jpeg = "89504e47", "ffd8ff"

    default = _mapping(shots["default"])
    assert Path(str(default["path"])).parent == contextdir / "screenshots"
    assert default["head"] == png

    relative = _mapping(shots["relative_jpeg"])
    assert Path(str(relative["path"])) == (workspace / "shots" / "page.jpg").resolve()
    assert str(relative["head"]).startswith(jpeg)

    element = _mapping(shots["absolute_element_png"])
    assert Path(str(element["path"])) == (contextdir / "element.png").resolve()
    assert element["head"] == png

    typed = _mapping(shots["typed"])
    assert Path(str(typed["path"])) == (workspace / "typed.bin").resolve()
    assert typed["head"] == png

    as_path = _mapping(shots["pathlib_path"])
    assert Path(str(as_path["path"])) == (contextdir / "as_path.webp").resolve()
    assert as_path["head"] == "52494646"  # RIFF, the WebP container

    assert _mapping(shots["unsupported_suffix"])["rejected"] is True
    assert _mapping(shots["unwritable"])["rejected"] is True


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_a_first_browser_block_works_without_asking_info(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BROWSER-LEAN-006: Playwright's own spelling is enough to start.

    The opening block creates a session, opens a page, goes to a URL, builds a
    locator and acts on it. What this adds to the lifecycle assertions above is
    that nothing in the Run asked `info` first: the Agent read the browser's
    entry call in the static row it always holds.
    """
    report = await _observed_browser_lifecycle(module_temp_root, monkeypatch)

    recorded = report["recorded_tool_names"]
    assert isinstance(recorded, list)
    assert "browser.create" in recorded
    assert "browser.page.goto" in recorded
    assert "browser.locator.click" in recorded
    assert [name for name in recorded if str(name).split(".")[0] == "info"] == []
    assert report["status_text"] == "clicked"


# BROWSER-TIMEOUT-*: the Host runs with a Step compute deadline of this many
# seconds, so the budget every browser call derives from it is seconds, not
# tens of seconds, and a call that outlived its Step would be killed here.
_STEP_DEADLINE_SECONDS = 20

# The Step budget observation makes two calls that run to the in-Step bound
# in one Step, each granted that bound only while the Step has it to spare
# after the reserve, so its Step is given room for both.
_BUDGET_STEP_DEADLINE_SECONDS = 2 * _STEP_DEADLINE_SECONDS

# A click reaches Playwright only after a syscall round trip, which a loaded
# machine stretches: a button that must outlast the click appears this long
# after the in-Step bound, not at it.
_LATE_BUTTON_MS = IN_STEP_BOUND_MS + 2000

_WAIT_TIMEOUT = re.compile(r"timed out after ([\d.]+) seconds")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed prepared-browser session and page navigation; interpolation supplies only the local fixture port, with no dependency installation.",
)
def _budget_open_program(port: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Opening the page whose buttons appear on a schedule.",
        f"""report = None
budget_url = "http://0.0.0.0:{port}/budget.html"
session = await browser.create()
page = await session.new_page()
await page.goto(budget_url)""",
    )


# One CodeRun: an absent button raises inside the CodeRun and the next read
# still runs; a button that appears inside the action window is clicked; one
# that appears after it is not. A click that outlived its window may still
# land, so its owning page is closed: the target appearing later can no longer
# be clicked by it. The CodeRun opens a fresh page after each such click.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed browser click/locator probes against the prepared fixture page; interpolation supplies only the late-button millisecond delay, not executable command source.",
)
def _build_budget_actions_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Clicking buttons that are absent, soon and late.",
        f"""report = None
absent_error = None
try:
    await page.get_by_role("button", name="Absent").click()
except BaseException as exc:
    absent_error = str(exc)
    absent_kind = type(exc).__name__
absent_closed_page = None
try:
    await page.title()
except BaseException as exc:
    absent_closed_page = str(exc)
page = await session.new_page()
await page.goto(budget_url)
status_after_absent = await page.locator("#status").text_content()
await page.evaluate("window.appear('soon', 'Soon', 300)")
soon_error = None
try:
    await page.get_by_role("button", name="Soon").click()
except BaseException as exc:
    soon_error = str(exc)
clicks_after_soon = await page.evaluate("window.clicks.join(',')")
await page.evaluate("window.appear('late', 'Late', {_LATE_BUTTON_MS})")
late_error = None
try:
    await page.get_by_role("button", name="Late").click()
except BaseException as exc:
    late_error = str(exc)
    late_kind = type(exc).__name__
late_closed_page = None
try:
    await page.title()
except BaseException as exc:
    late_closed_page = str(exc)
page = await session.new_page()
await page.goto(budget_url)
None""",
    )


_BUDGET_ACTIONS_PROGRAM = _build_budget_actions_program()

# A wait that should last until its condition holds names a large timeout:
# it is still pending a second after it starts, and completes when its
# button appears.
_BUDGET_WAIT_UNBOUNDED_PROGRAM = execute_python_turn(
    "Waiting with a large bound, finding the wait still pending, then making its button appear.",
    """import asyncio
import time

oversized_wait = await page.get_by_role("button", name="Never").wait_for(timeout=300000).handle()
oversized_error = type(oversized_wait).__name__
long_wait = await page.get_by_role("button", name="Eventually").wait_for(timeout=600000).handle()
long_parked_at = time.time()
await asyncio.sleep(1)
long_woke_after = time.time() - long_parked_at

async def read_pending(wait):
    try:
        async with asyncio.timeout(0):
            await wait
        return "ready"
    except TimeoutError:
        return "pending"
    except BaseException as exc:
        return type(exc).__name__

long_after_expiry = await read_pending(long_wait)
await page.evaluate("window.appear('eventually', 'Eventually', 300)")

async def read_result(wait):
    try:
        return await wait
    except BaseException as exc:
        return {"raised": type(exc).__name__, "message": str(exc)}

long_result = await read_result(long_wait)""",
)

# The named wait has its own CodeRun so its bound does not depend on how long
# the waits above took. The inference continues at once; the next CodeRun
# reads the wait.
_BUDGET_WAIT_EXPLICIT_PROGRAM = execute_python_turn(
    "Waiting two seconds for a button that never appears.",
    """explicit_wait = await page.get_by_role("button", name="Never").wait_for(timeout=2000).handle()
None""",
)

_BUDGET_EXPLICIT_RESULT_PROGRAM = execute_python_turn(
    "Reading the explicit wait failure and building the report.",
    """explicit_wait_error = None
try:
    await explicit_wait
except BaseException as exc:
    explicit_wait_error = str(exc)
report = {
    "absent_error": absent_error,
    "status_after_absent": status_after_absent,
    "soon_error": soon_error,
    "clicks_after_soon": clicks_after_soon,
    "absent_kind": absent_kind,
    "absent_closed_page": absent_closed_page,
    "late_error": late_error,
    "late_kind": late_kind,
    "late_closed_page": late_closed_page,
    "oversized_error": oversized_error,
    "long_woke_after": long_woke_after,
    "long_after_expiry": long_after_expiry,
    "long_result": long_result,
    "explicit_wait_error": explicit_wait_error,
}
await scenario_work.complete()
"""
    + written_report_return("report"),
)

_BUDGET_PROGRAM_COUNT = GROUNDED_WORK_PRELUDE_STEPS + 5


def _set_step_deadline(store_root: Path, seconds: int) -> None:
    """Give the Step's compute deadline this value.

    What a browser call may wait follows from it, through the class its member
    declares and the reserve the shared budget keeps
    (`perdura.abi.execution.syscall_budget`); there is no second configured
    number to set beside it.
    """
    config_path = instance_config_path(store_root)
    overlay = (
        yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if config_path.exists()
        else None
    ) or {}
    runtime = overlay.setdefault("runtime", {})
    runtime.setdefault("execution", {})["runtime_operation_timeout_seconds"] = seconds
    config_path.write_text(yaml.safe_dump(overlay, sort_keys=True), encoding="utf-8")


async def _browser_step_budget_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-step-budget" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        async with scripted_inference(
            store_root,
            monkeypatch,
            grounded_programs(
                _budget_open_program(fixture.port),
                _BUDGET_ACTIONS_PROGRAM,
                _BUDGET_WAIT_UNBOUNDED_PROGRAM,
                _BUDGET_WAIT_EXPLICIT_PROGRAM,
                _BUDGET_EXPLICIT_RESULT_PROGRAM,
            ),
        ):
            _set_step_deadline(store_root, _BUDGET_STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "exercise the browser timeouts",
                )

                steps = await _run_steps(store_root, run)
                step_errors: list[JsonValue] = [
                    step.error for step in steps if step.error is not None
                ]
                assert run.output is not None, (
                    f"the run returned no report; step_errors={step_errors!r} "
                    f"statuses={[step.status for step in steps]!r}"
                )
                report = await read_written_json_object(
                    store_root,
                    ContextId(run.context_id),
                    context="browser step budget run output",
                )
                return {
                    **report,
                    "step_count": run.step_count,
                    "step_errors": step_errors,
                }


async def _observed_browser_step_budget(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-step-budget",
        lambda attempt_root: _browser_step_budget_observation(
            attempt_root, monkeypatch
        ),
    )


def _timeout_named(message: object) -> float:
    """The limit of a browser wait, read from the sentence of its end."""
    assert isinstance(message, str), message
    found = _WAIT_TIMEOUT.search(message)
    assert found is not None, message
    return float(found.group(1))


@pytest.mark.xdist_group("browser-step-budget")
@pytest.mark.anyio
async def test_absent_locator_raises_inside_the_step_that_made_the_call(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_step_budget(module_temp_root, monkeypatch)

    # BROWSER-TIMEOUT-002: the except branch ran with Playwright's own message
    # and the read that follows it returned in the same Step.
    absent_error = report["absent_error"]
    assert isinstance(absent_error, str)
    assert report["absent_kind"] == "OperationOutcomeUnknown", absent_error
    assert "browser.locator.click" in absent_error
    # The next call on that page is refused: the page is closed.
    assert "Browser page is closed" in str(report["absent_closed_page"])
    assert report["status_after_absent"] == "idle"

    # Every scripted program settled once: no Step failed, was killed or retried.
    assert report["step_errors"] == []
    assert report["step_count"] == _BUDGET_PROGRAM_COUNT


@pytest.mark.xdist_group("browser-step-budget")
@pytest.mark.anyio
async def test_auto_wait_runs_inside_the_action_window_and_no_longer(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_step_budget(module_temp_root, monkeypatch)

    # BROWSER-TIMEOUT-005: 300 ms is inside the window; the late button is not.
    assert report["soon_error"] is None
    assert report["clicks_after_soon"] == "soon"
    late_error = report["late_error"]
    assert isinstance(late_error, str)
    assert report["late_kind"] == "OperationOutcomeUnknown", late_error
    assert "browser.locator.click" in late_error


@pytest.mark.xdist_group("browser-step-budget")
@pytest.mark.anyio
async def test_a_timed_out_click_does_not_happen_when_its_target_appears(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_step_budget(module_temp_root, monkeypatch)

    # BROWSER-TIMEOUT-004: the click outlived its window with its outcome
    # unknown, so its owning page was closed and the button that appears
    # later cannot receive it.
    assert report["late_kind"] == "OperationOutcomeUnknown", report["late_error"]
    assert "Browser page is closed" in str(report["late_closed_page"])


@pytest.mark.xdist_group("browser-step-budget")
@pytest.mark.anyio
async def test_a_durable_wait_outlives_the_agents_own_wait_until_its_timeout(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_browser_step_budget(module_temp_root, monkeypatch)

    # A second after it started the wait is still pending; it completes when
    # the button appears, which it did not do at the wait's start.
    long_woke_after = report["long_woke_after"]
    assert isinstance(long_woke_after, float)
    assert long_woke_after >= 1
    assert report["long_after_expiry"] == "pending"
    assert report["long_result"] == {
        "wait_kind": "locator_state",
        "value": None,
        "held_at_start": False,
    }

    # A named timeout is milliseconds and fails the wait as an Operation outcome.
    assert _timeout_named(report["explicit_wait_error"]) == 2

    # A timeout far past the in-Step bound still returns a Handle.
    assert report["oversized_error"] == "BrowserWaitHandle"


# Mailbox fold of a snapshot longer than the one Mailbox item bound, locator-handle
# restore across Steps, page-handle restore across Steps, screenshot media in
# the next Provider prompt, and a durable millisecond wait.
# Playwright equality of those surfaces lives in
# tests/unit/plugins/builtin/test_browser_playwright_parity.py.

_CHAIN_PAGE_BODY = (
    b"<html><head><title>Chain Fixture</title></head><body><main>"
    b"<button type='button' onclick=\"window.clicks.push('go')\">Go</button>"
    b"<button type='button' onclick=\"window.clicks.push('start')\">Start</button>"
    b"<div style='cursor:pointer' onclick=\"window.clicks.push('card')\">Card</div>"
    b"<ul><li><span>Yoga</span> 1h</li><li><span>Swim</span> 2h</li>"
    b"<li><span>Yoga</span> 3h</li></ul>"
    b"<iframe id='f' src='/inner.html'></iframe>"
    b"<pre id='big'>xxxx</pre>"
    b"<script>window.clicks = [];</script></main></body></html>"
)
_FIXTURE_PAGES["/chain.html"] = _CHAIN_PAGE_BODY
_PAGE_ONE_BODY = (
    b"<html><head><title>Page One</title></head><body><main>"
    b"<h1>Page One</h1>"
    b"<a href='/page2.html'>Next page</a>"
    b"</main></body></html>"
)
_PAGE_TWO_BODY = (
    b"<html><head><title>Page Two</title></head><body><main>"
    b"<h1>Page Two</h1><a href='/page1.html'>Back</a></main></body></html>"
)
_FIXTURE_PAGES["/page1.html"] = _PAGE_ONE_BODY
_FIXTURE_PAGES["/page2.html"] = _PAGE_TWO_BODY
_PLAYWRIGHT_PAGE_BODY = (
    b"<html><head><title>Playwright Fixture</title></head><body><main>"
    b"<p id='plain'>plain</p>"
    b"</main></body></html>"
)
_FIXTURE_PAGES["/playwright.html"] = _PLAYWRIGHT_PAGE_BODY

# Read results remain Python values and recorded calls; synchronous results
# are not posted again as Mailbox records (prompt closure F2).
# Each read is its own Step. The page opened below is the same Goal's handle.
# The two attribute reads stay together: their fold is one Mailbox.
_READ_ROWS_OPEN_PROGRAM = execute_python_turn(
    "Opening the large page the reads will use.",
    """report = None
session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:__PORT__/big.html")
buttons = page.locator("button")
main = page.locator("main")""",
)
_READ_ROWS_SNAPSHOT_PROGRAM = execute_python_turn(
    "Reading the page's accessible snapshot.",
    """big_snapshot = await page.aria_snapshot(mode="ai")""",
)
_READ_ROWS_TEXTS_PROGRAM = execute_python_turn(
    "Reading every button's text.",
    """texts = await buttons.all_inner_texts()""",
)
_READ_ROWS_SCALARS_PROGRAM = execute_python_turn(
    "Reading the button count and the page title.",
    """count = await buttons.count()
title = await page.title()""",
)
_READ_ROWS_LABELS_PROGRAM = execute_python_turn(
    "Reading the button labels with a script.",
    """labels = await page.evaluate(
    "() => Array.from(document.querySelectorAll('button')).slice(0, 200).map(b => b.textContent)"
)""",
)
_READ_ROWS_SMALL_PROGRAM = execute_python_turn(
    "Reading a small script result.",
    """small = await page.evaluate("() => 1 + 1")""",
)
_READ_ROWS_ATTRIBUTES_PROGRAM = execute_python_turn(
    "Reading the long and short attributes and recording every read.",
    """long_note = await main.get_attribute("data-note")
short_note = await main.get_attribute("data-short")
report = {
    "big_snapshot": big_snapshot,
    "texts": texts,
    "count": count,
    "title": title,
    "labels": labels,
    "small": small,
    "long_note": long_note,
    "short_note": short_note,
}""",
)
_READ_ROWS_PROGRAMS = (
    _READ_ROWS_OPEN_PROGRAM,
    _READ_ROWS_SNAPSHOT_PROGRAM,
    _READ_ROWS_TEXTS_PROGRAM,
    _READ_ROWS_SCALARS_PROGRAM,
    _READ_ROWS_LABELS_PROGRAM,
    _READ_ROWS_SMALL_PROGRAM,
    _READ_ROWS_ATTRIBUTES_PROGRAM,
    _RETURN_REPORT_PROGRAM,
)
_READ_ROWS_PROGRAM_COUNT = len(_READ_ROWS_PROGRAMS)


def _extend_retained(accumulated: list[JsonValue], incoming: list[JsonValue]) -> None:
    """Append only the additions from an overlapping retained window."""
    if incoming[: len(accumulated)] == accumulated:
        accumulated.extend(incoming[len(accumulated) :])
    else:
        accumulated.extend(incoming)


async def _browser_read_rows_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-read-rows" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        programs = tuple(
            program.replacing("__PORT__", str(fixture.port))
            for program in _READ_ROWS_PROGRAMS
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "read a large page and keep what the reads returned",
                )

                steps = await _run_steps(store_root, run)
                step_errors: list[JsonValue] = [
                    step.error for step in steps if step.error is not None
                ]
                assert run.output is not None, (
                    f"the run returned no report; step_errors={step_errors!r} "
                    f"statuses={[step.status for step in steps]!r}"
                )
                report = await read_written_json_object(
                    store_root,
                    ContextId(run.context_id),
                    context="browser read rows run output",
                )
                calls = _recorded_calls(steps)
                return {
                    "agent": report,
                    "step_count": run.step_count,
                    "step_errors": step_errors,
                    "calls": [
                        {
                            "name": call.name,
                            "error": call.error_summary,
                            "result": call.result_excerpt,
                        }
                        for call in calls
                    ],
                }


async def _observed_browser_read_rows(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-read-rows",
        lambda attempt_root: _browser_read_rows_observation(attempt_root, monkeypatch),
    )


@pytest.mark.xdist_group("browser-read-rows")
@pytest.mark.anyio
async def test_browser_reads_keep_full_values_and_record_the_calls(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_browser_read_rows(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    big_snapshot = agent["big_snapshot"]
    assert isinstance(big_snapshot, str)
    assert len(big_snapshot) > OBSERVATION_TEXT_CHAR_LIMIT
    texts = _string_list(agent["texts"])
    assert len(texts) == 2500
    assert agent["count"] == len(texts)
    assert _string_list(agent["labels"]) == texts[:200]
    assert agent["small"] == 2
    long_note, short_note = agent["long_note"], agent["short_note"]
    assert isinstance(long_note, str)
    assert isinstance(short_note, str)
    assert len(long_note) > MAILBOX_ITEM_TEXT_CHAR_LIMIT
    assert len(short_note) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    calls = [_mapping(call) for call in _list(observed["calls"])]
    reads = [
        call
        for call in calls
        if str(call["name"]).rsplit(".", 1)[-1]
        in {
            "aria_snapshot",
            "all_inner_texts",
            "count",
            "title",
            "evaluate",
            "get_attribute",
        }
    ]
    assert len(reads) == 8
    assert all(call["error"] is None for call in reads)
    assert observed["step_errors"] == []
    assert observed["step_count"] == _READ_ROWS_PROGRAM_COUNT


# KEEP: unique assertion is using the held chain in the next Step.
# Opening each page is its own Step. Clicking and reading the click stay in
# one Step, and the following Step uses the locator that Step held.
_CHAIN_OPEN_PAGE_PROGRAM = execute_python_turn(
    "Opening the page that will hold the locator chain.",
    """report = None
session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:__PORT__/chain.html")""",
)
_CHAIN_OPEN_OTHER_PROGRAM = execute_python_turn(
    "Opening the other page that stays open after the chain's page closes.",
    """other = await session.new_page()
await other.goto("http://0.0.0.0:__PORT__/chain.html")""",
)
_CHAIN_CLICK_PROGRAM = execute_python_turn(
    "Clicking through the chain and holding the button locator.",
    """await page.get_by_role("button", name="Go").click()
clicks_after_unknown_option = await page.evaluate("window.clicks.join(',')")
held = page.get_by_role("button", name="Go")""",
)

_CHAIN_RESTORE_PROGRAM = execute_python_turn(
    "Using a chain held from the previous Step, then closing its page.",
    """report = None
await held.click()
clicks_after_restore = await page.evaluate("window.clicks.join(',')")
await page.close()
try:
    await held.click()
    after_page_close = "clicked"
except BaseException as exc:
    after_page_close = type(exc).__name__ + ": " + str(exc)
other_page_still_counts = await other.get_by_role("listitem").count()
report = {
    "clicks_after_unknown_option": clicks_after_unknown_option,
    "clicks_after_restore": clicks_after_restore,
    "after_page_close": after_page_close,
    "other_page_still_counts": other_page_still_counts,
}
"""
    + written_report_return("report"),
)

_CHAIN_PROGRAMS = (
    _CHAIN_OPEN_PAGE_PROGRAM,
    _CHAIN_OPEN_OTHER_PROGRAM,
    _CHAIN_CLICK_PROGRAM,
    _CHAIN_RESTORE_PROGRAM,
)
_CHAIN_RESTORE_PROGRAM_COUNT = len(_CHAIN_PROGRAMS)


@pytest.mark.xdist_group("browser-restore")
@pytest.mark.anyio
async def test_a_chain_is_used_from_its_identity_and_fails_once_its_page_is_closed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_browser_restore(module_temp_root, monkeypatch, "chain")
    agent = _mapping(observed["agent"])
    clicks_after_unknown_option = str(agent["clicks_after_unknown_option"])
    assert agent["clicks_after_restore"] == clicks_after_unknown_option + ",go"
    after_close = str(agent["after_page_close"])
    assert after_close != "clicked"
    assert "no longer held" in after_close
    assert agent["other_page_still_counts"] == 3
    assert observed["step_errors"] == []
    assert observed["step_count"] == _CHAIN_RESTORE_PROGRAM_COUNT


_PAGE_RESTORE_PROGRAM_COUNT = 2

# KEEP: unique assertion is using the held page in the next Step.
_PAGE_HOLD_PROGRAM = execute_python_turn(
    "Holding a page across a Step boundary.",
    """report = None
base = "http://0.0.0.0:__PORT__"
session = await browser.create()
page = await session.new_page()
await page.goto(base + "/page1.html")
url_before_restore = page.url""",
)

_PAGE_RESTORE_PROGRAM = execute_python_turn(
    "Using the page and session held from the previous Step.",
    """report = None
url_restored = page.url
await page.get_by_role("link", name="Next page").click()
url_after_restored_click = page.url
session_pages_restored = [held.page_id for held in session.pages]
await session.close()
report = {
    "url_before_restore": url_before_restore,
    "url_restored": url_restored,
    "url_after_restored_click": url_after_restored_click,
    "session_pages_restored": session_pages_restored,
    "page_id": page.page_id,
}
"""
    + written_report_return("report"),
)

# The held-chain and held-page scenarios: two Runs on one Host, each held
# across its own Step boundary.
_RESTORE_SCENARIOS = {
    "chain": (
        _CHAIN_PROGRAMS,
        "restore a held browser locator chain",
    ),
    "page": (
        (_PAGE_HOLD_PROGRAM, _PAGE_RESTORE_PROGRAM),
        "restore a held browser page",
    ),
}


async def _browser_restore_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-restore" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        async with scripted_inference(
            store_root,
            monkeypatch,
            tuple(
                program.replace("__PORT__", str(fixture.port))
                for programs, _task in _RESTORE_SCENARIOS.values()
                for program in programs
            ),
        ):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                observed: JsonObject = {}
                for name, (_programs, task) in _RESTORE_SCENARIOS.items():
                    run = await execute_agent_program(
                        client,
                        task,
                    )

                    steps = await _run_steps(store_root, run)
                    step_errors: list[JsonValue] = [
                        step.error for step in steps if step.error is not None
                    ]
                    assert run.output is not None, (
                        f"the {name} run returned no report; "
                        f"step_errors={step_errors!r} "
                        f"statuses={[step.status for step in steps]!r}"
                    )
                    observed[name] = {
                        "agent": await read_written_json_object(
                            store_root,
                            ContextId(run.context_id),
                            context=f"browser {name} restore run output",
                        ),
                        "base": f"http://0.0.0.0:{fixture.port}",
                        "step_count": run.step_count,
                        "step_errors": step_errors,
                    }
                return observed


async def _observed_browser_restore(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "browser-restore",
        lambda attempt_root: _browser_restore_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, scenario, context="browser restore scenarios")


@pytest.mark.xdist_group("browser-restore")
@pytest.mark.anyio
async def test_a_page_handle_is_restored_and_refreshed_in_the_next_step(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_browser_restore(module_temp_root, monkeypatch, "page")
    agent = _mapping(observed["agent"])
    base = observed["base"]
    assert isinstance(base, str)
    assert agent["url_restored"] == agent["url_before_restore"]
    assert agent["url_after_restored_click"] == f"{base}/page2.html"
    assert agent["session_pages_restored"] == [agent["page_id"]]
    assert observed["step_errors"] == []
    assert observed["step_count"] == _PAGE_RESTORE_PROGRAM_COUNT


# KEEP: unique assertion is the Provider prompt showing screenshot media.
# Each screenshot is its own Step on the page the first Step opened. The
# report Step does not return; the following Step returns the names.
_PINNED_SCREENSHOT_OPEN_PROGRAM = execute_python_turn(
    "Opening the page the pinned screenshots will show.",
    """report = None
session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:__PORT__/chain.html")""",
)
_PINNED_SCREENSHOT_WEBP_PROGRAM = execute_python_turn(
    "Taking the WebP screenshot the pinned release declares.",
    """webp_path = await page.screenshot(type="webp")""",
)
_PINNED_SCREENSHOT_PNG_PROGRAM = execute_python_turn(
    "Taking the PNG screenshot and recording both names.",
    """png_path = await page.screenshot()
report = {
    "webp_name": webp_path.rsplit("/", 1)[-1],
    "png_name": png_path.rsplit("/", 1)[-1],
}""",
)
_PINNED_SCREENSHOT_PROGRAMS = (
    _PINNED_SCREENSHOT_OPEN_PROGRAM,
    _PINNED_SCREENSHOT_WEBP_PROGRAM,
    _PINNED_SCREENSHOT_PNG_PROGRAM,
    _RETURN_REPORT_PROGRAM,
)
_PINNED_SIGNATURE_PROGRAM_COUNT = len(_PINNED_SCREENSHOT_PROGRAMS)


async def _browser_pinned_screenshot_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-pinned-signatures" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        programs = tuple(
            program.replacing("__PORT__", str(fixture.port))
            for program in _PINNED_SCREENSHOT_PROGRAMS
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "show pinned Playwright screenshots",
                )

                steps = await _run_steps(store_root, run)
                step_errors: list[JsonValue] = [
                    step.error for step in steps if step.error is not None
                ]
                assert run.output is not None, (
                    f"the run returned no report; step_errors={step_errors!r} "
                    f"statuses={[step.status for step in steps]!r}"
                )
                shown_media_types: list[JsonValue] = []
                for step in steps:
                    shown = await read_test_context_step_context(
                        store_root,
                        ContextId(run.context_id),
                        step.step_id,
                    )
                    step_media = [
                        str(block["media_type"])
                        for message in shown.full_context
                        if not isinstance(message.content, str)
                        for block in message.content
                        if isinstance(block, dict) and block.get("type") == "media_ref"
                    ]
                    _extend_retained(shown_media_types, step_media)
                return {
                    "agent": await read_written_json_object(
                        store_root,
                        ContextId(run.context_id),
                        context="browser pinned screenshot output",
                    ),
                    "shown_media_types": shown_media_types,
                    "step_count": run.step_count,
                    "step_errors": step_errors,
                }


async def _observed_browser_pinned_screenshots(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-pinned-signatures",
        lambda attempt_root: _browser_pinned_screenshot_observation(
            attempt_root, monkeypatch
        ),
    )


@pytest.mark.anyio
async def test_a_webp_screenshot_is_shown_as_the_image_it_is(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_browser_pinned_screenshots(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    assert str(agent["webp_name"]).endswith(".webp")
    assert str(agent["png_name"]).endswith(".png")
    assert _string_list(observed["shown_media_types"]) == ["image/webp", "image/png"]
    assert observed["step_errors"] == []
    assert observed["step_count"] == _PINNED_SIGNATURE_PROGRAM_COUNT


_PLAYWRIGHT_WAIT_PROGRAM_COUNT = GROUNDED_WORK_PRELUDE_STEPS + 2

# KEEP: named_wake — millisecond wait parks; the next Provider turn is a new Step.
_PLAYWRIGHT_WAIT_PROGRAM = execute_python_turn(
    "Starting a durable millisecond wait that cannot finish.",
    """report = None
session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:__PORT__/playwright.html")
short_wait = page.wait_for_function("window.never === true", timeout=1500)
None""",
)

_PLAYWRIGHT_WAIT_RESULT_PROGRAM = execute_python_turn(
    "Reading how the millisecond wait ended.",
    """try:
    short_wait_error = await short_wait
    short_wait_raised = None
except BaseException as exc:
    short_wait_error = None
    short_wait_raised = str(exc)
report = {"short_wait_raised": short_wait_raised}
await scenario_work.complete()
"""
    + written_report_return("report"),
)


async def _browser_playwright_wait_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-playwright" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        async with scripted_inference(
            store_root,
            monkeypatch,
            grounded_programs(
                _PLAYWRIGHT_WAIT_PROGRAM.replacing("__PORT__", str(fixture.port)),
                _PLAYWRIGHT_WAIT_RESULT_PROGRAM,
            ),
        ):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "time a durable Playwright wait against work.wait",
                )

                steps = await _run_steps(store_root, run)
                step_errors: list[JsonValue] = [
                    step.error for step in steps if step.error is not None
                ]
                assert run.output is not None, (
                    f"the run returned no report; step_errors={step_errors!r} "
                    f"statuses={[step.status for step in steps]!r}"
                )
                return {
                    "agent": await read_written_json_object(
                        store_root,
                        ContextId(run.context_id),
                        context="browser playwright wait run output",
                    ),
                    "step_count": run.step_count,
                    "step_errors": step_errors,
                }


async def _observed_browser_playwright_wait(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-playwright",
        lambda attempt_root: _browser_playwright_wait_observation(
            attempt_root, monkeypatch
        ),
    )


@pytest.mark.anyio
async def test_a_browser_timeout_is_playwright_milliseconds(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_browser_playwright_wait(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    raised = agent["short_wait_raised"]
    assert isinstance(raised, str)
    assert _timeout_named(raised) == 1.5
    assert observed["step_errors"] == []
    assert observed["step_count"] == _PLAYWRIGHT_WAIT_PROGRAM_COUNT


# A session ended in the Step that opened it, or a Step after, is ended once.
# The Step that ends a session keeps no name on it, so the release of
# unreachable sessions at that Step's end considers it. Each article page is
# opened, read and closed in its own Step. A later close, an async-with page,
# a shell session, a browser closed in the Step that opened it, and a session
# left unbound are separate constructions.
# KEEP: unique assertion is closing, in a later Step, a page this Step holds.
_SESSION_END_OPEN_PROGRAM = execute_python_turn(
    "Opening a session and a page to close in a later Step.",
    """report = None
page_url = "http://0.0.0.0:__PORT__/page.html"
browser_session = await browser.create()
kept = await browser_session.new_page()
await kept.goto(page_url)
kept_id = kept.page_id
looped = []
titles = []""",
)


def _session_end_article_program(article: str) -> ExecutePythonTurn:
    """Open, read and close one article page in the Step that opened it."""

    return execute_python_turn(
        f"Open, read, and close article {article} in this Step.",
        """page = await browser_session.new_page()
looped.append(page.page_id)
await page.goto(page_url)
titles.append(await page.evaluate("() => document.title"))
await page.close()""",
    )


# KEEP: the live-page list is read after every article has closed, before the
# page opened above is closed.
_SESSION_END_AFTER_LOOP_PROGRAM = execute_python_turn(
    "Listing pages still open after the article visits.",
    """pages_after_loop = [live.page_id for live in browser_session.pages]""",
)

# KEEP: the page the first Step still holds is closed once, in this later Step.
_SESSION_END_KEPT_PROGRAM = execute_python_turn(
    "Close the page opened in the first Step.",
    """await kept.close()
del kept""",
)

# KEEP: async with opens and closes its page once in this Step.
_SESSION_END_SCOPED_PROGRAM = execute_python_turn(
    "Open and close one page with async with.",
    """async with await browser_session.new_page() as scoped:
    scoped_id = scoped.page_id
    await scoped.goto(page_url)
scoped_is_closed = scoped.is_closed()
pages_after_scope = [live.page_id for live in browser_session.pages]
del scoped""",
)

# KEEP: the shell session is opened and closed once in this Step.
_SESSION_END_SHELL_PROGRAM = execute_python_turn(
    "Opening and closing a shell session in this Step.",
    """terminal = await shell.new_session()
terminal_id = terminal.session_id
await terminal.close()
del terminal""",
)

# KEEP: this browser is opened and closed once in this Step, and its page
# goes with it.
_SESSION_END_CLOSED_BROWSER_PROGRAM = execute_python_turn(
    "Opening and closing a browser session in this Step.",
    """closed_session = await browser.create()
closed_session_page = await closed_session.new_page()
closed_session_id = closed_session.browser_id
closed_session_page_id = closed_session_page.page_id
await closed_session.close()
page_of_closed_session_is_closed = closed_session_page.is_closed()
pages_of_closed_session = [live.page_id for live in closed_session.pages]
del closed_session, closed_session_page""",
)

_SESSION_END_REPORT_PROGRAM = execute_python_turn(
    "Reporting what the previous Step observed.",
    """report = {
    "browser_id": browser_session.browser_id,
    "kept": kept_id,
    "looped": looped,
    "titles": titles,
    "pages_after_loop": pages_after_loop,
    "scoped": scoped_id,
    "scoped_is_closed": scoped_is_closed,
    "pages_after_scope": pages_after_scope,
    "terminal": terminal_id,
    "closed_session": closed_session_id,
    "closed_session_page": closed_session_page_id,
    "page_of_closed_session_is_closed": page_of_closed_session_is_closed,
    "pages_of_closed_session": pages_of_closed_session,
}
"""
    + written_report_return("report"),
)

_SESSION_END_PROGRAMS = (
    _SESSION_END_OPEN_PROGRAM,
    _session_end_article_program("a"),
    _session_end_article_program("b"),
    _session_end_article_program("c"),
    _SESSION_END_AFTER_LOOP_PROGRAM,
    _SESSION_END_KEPT_PROGRAM,
    _SESSION_END_SCOPED_PROGRAM,
    _SESSION_END_SHELL_PROGRAM,
    _SESSION_END_CLOSED_BROWSER_PROGRAM,
    _SESSION_END_REPORT_PROGRAM,
)
_SESSION_END_PROGRAM_COUNT = len(_SESSION_END_PROGRAMS)

_SESSION_END_OPERATIONS = frozenset(
    {"browser.close", "browser.page.close", "shell.close"}
)
_SESSION_IDENTITY_FIELDS = ("browser_id", "page_id", "session_id")


async def _release_returned_workspace(client: Client, context_id: str) -> None:
    """Finish the returned workspace's release before the Host stops.

    Perdura reclaims a returned workspace in the background, and that release
    closes the browser the Agent left open. Stopping the Host while the close is
    in flight would hand a busy machine's browser exit to the Host's stop
    deadline. Whichever of this archive and the reclaim commits first closes the
    workspace; the lifecycle read then waits for that close.
    """

    workspace = SdkContextId(context_id)
    current = await client.workspaces.lifecycle(workspace)
    assert isinstance(current, Success), current
    if current.unwrap().lifecycle is ContextLifecycle.OPEN:
        await client.workspaces.archive(
            workspace,
            PublicWorkspaceArchiveRequest(expected_revision=current.unwrap().revision),
            wait_for_archived=False,
            idempotency_key=IdempotencyKey(f"release-returned-workspace:{context_id}"),
        )
    closed = await client.workspaces.lifecycle(workspace, wait_for_archived=True)
    assert isinstance(closed, Success), closed
    assert closed.unwrap().lifecycle is ContextLifecycle.CLOSED, closed


async def _session_end_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "browser-session-end" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    with _PageFixture() as fixture:
        programs = tuple(
            program.replace("__PORT__", str(fixture.port))
            for program in _SESSION_END_PROGRAMS
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "end browser and shell sessions in the CodeRun that opened them",
                )

                steps = await _run_steps(store_root, run)
                step_errors: list[JsonValue] = [
                    step.error for step in steps if step.error is not None
                ]
                assert run.output is not None, (
                    f"the run returned no report; step_errors={step_errors!r} "
                    f"statuses={[step.status for step in steps]!r}"
                )
                state = await read_test_context_state(
                    store_root, ContextId(run.context_id)
                )
                operations = state.operations
                ends: list[JsonValue] = []
                for operation in operations:
                    if str(operation.request.name) not in _SESSION_END_OPERATIONS:
                        continue
                    arguments = _mapping(operation.request.arguments)
                    ends.append(
                        {
                            "operation": str(operation.request.name),
                            "identity": {
                                field: arguments[field]
                                for field in _SESSION_IDENTITY_FIELDS
                                if field in arguments
                            },
                            "outcome": None
                            if operation.outcome is None
                            else operation.outcome.value,
                        }
                    )
                failed_operations: list[JsonValue] = [
                    str(operation.request.name)
                    for operation in operations
                    if operation.error is not None
                ]
                agent_report = await read_written_json_object(
                    store_root,
                    ContextId(run.context_id),
                    context="session end run output",
                )
                await _release_returned_workspace(client, run.context_id)
                return {
                    "agent": agent_report,
                    "ends": ends,
                    "failed_operations": failed_operations,
                    "step_count": run.step_count,
                    "step_errors": step_errors,
                }


async def _observed_session_ends(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "browser-session-end",
        lambda attempt_root: _session_end_observation(attempt_root, monkeypatch),
    )


def _ends_of(observed: JsonObject, **identity: JsonValue) -> list[JsonValue]:
    """The outcome of every end the Host recorded for one session identity."""
    return [
        _mapping(end)["outcome"]
        for end in _list(observed["ends"])
        if _mapping(end)["identity"] == identity
    ]


@pytest.mark.xdist_group("browser-session-end")
@pytest.mark.anyio
async def test_a_page_opened_in_a_step_closes_in_it_and_is_closed_once(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_session_ends(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    browser_id = agent["browser_id"]
    looped = _list(agent["looped"])

    assert agent["titles"] == ["Lane Browser Fixture"] * 3
    assert len(set(_string_list(agent["looped"]))) == 3
    # Each close reached the Host once and succeeded, and the session lists
    # only the page that was still open.
    assert [
        _ends_of(observed, browser_id=browser_id, page_id=page_id) for page_id in looped
    ] == [["succeeded"]] * 3
    assert agent["pages_after_loop"] == [agent["kept"]]
    assert observed["failed_operations"] == []
    assert observed["step_errors"] == []
    assert observed["step_count"] == _SESSION_END_PROGRAM_COUNT


@pytest.mark.xdist_group("browser-session-end")
@pytest.mark.anyio
async def test_a_page_closed_in_a_later_step_or_by_async_with_is_closed_once(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_session_ends(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    browser_id = agent["browser_id"]

    assert _ends_of(observed, browser_id=browser_id, page_id=agent["kept"]) == [
        "succeeded"
    ]
    assert _ends_of(observed, browser_id=browser_id, page_id=agent["scoped"]) == [
        "succeeded"
    ]
    assert agent["scoped_is_closed"] is True
    assert agent["pages_after_scope"] == []


@pytest.mark.xdist_group("browser-session-end")
@pytest.mark.anyio
async def test_a_closed_session_ends_its_pages_and_a_shell_session_is_closed_once(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed_session_ends(module_temp_root, monkeypatch)
    agent = _mapping(observed["agent"])
    closed_session = agent["closed_session"]

    assert _ends_of(observed, browser_id=closed_session) == ["succeeded"]
    # The process took its page with it, so the page is not closed by itself.
    assert (
        _ends_of(
            observed, browser_id=closed_session, page_id=agent["closed_session_page"]
        )
        == []
    )
    assert agent["page_of_closed_session_is_closed"] is True
    assert agent["pages_of_closed_session"] == []
    assert _ends_of(observed, session_id=agent["terminal"]) == ["succeeded"]


@pytest.mark.anyio
async def test_page_input_properties_record_only_calls_and_keep_siblings_after_timeout(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = module_temp_root / "browser-input-devices" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    # The page, the keyboard, the mouse and the sibling page are separate
    # Steps on one retained session. Shift-down and the press that exceeds
    # the in-Step bound stay together. The sibling press is the next Step.
    open_page = execute_python_turn(
        "Opening the page whose input devices the later Steps use.",
        """session = await browser.create()
page = await session.new_page()
await page.goto("http://127.0.0.1:__PORT__/page.html")""",
    )
    keyboard_step = execute_python_turn(
        "Using the page keyboard and recording its identity.",
        """keyboard = page.keyboard
saved_devices = {"keyboard": keyboard, "mouse": page.mouse, "touchscreen": page.touchscreen}
same_identity = keyboard.identity_data() == page.keyboard.identity_data()
await page.get_by_role("textbox").focus()
await keyboard.insert_text("中文")
await keyboard.down("Shift")
await keyboard.up("Shift")""",
    )
    mouse_step = execute_python_turn(
        "Using the page mouse.",
        """await page.mouse.move(20, 20, steps=2)
await page.mouse.click(20, 20)
await page.mouse.wheel(0, 10)""",
    )
    sibling_open = execute_python_turn(
        "Opening a sibling page on the same session.",
        """sibling = await session.new_page()
await sibling.goto("http://127.0.0.1:__PORT__/page.html")""",
    )
    uncertain_press = execute_python_turn(
        "Using the retained keyboard, including one press past the in-Step bound.",
        """await page.get_by_role("textbox").focus()
await saved_devices["keyboard"].insert_text(" next")
text = await page.get_by_role("textbox").input_value()
await keyboard.down("Shift")
try:
    await keyboard.press("a", delay=__DELAY__)
except Exception as error:
    uncertain_kind = type(error).__name__""",
    )
    sibling_report = execute_python_turn(
        "Pressing the sibling page and reporting the input effects.",
        """await sibling.get_by_role("textbox").focus()
await sibling.keyboard.press("b")
report = {"text": text, "same_identity": same_identity,
          "uncertain_kind": uncertain_kind,
          "sibling_text": await sibling.get_by_role("textbox").input_value(),
          "pages": len(session.pages)}
await scenario_work.complete()
"""
        + written_report_return("report"),
    )
    with _PageFixture() as fixture:
        programs = grounded_programs(
            open_page.replacing("__PORT__", str(fixture.port)),
            keyboard_step,
            mouse_step,
            sibling_open.replacing("__PORT__", str(fixture.port)),
            uncertain_press.replacing("__DELAY__", str(IN_STEP_BOUND_MS + 1000)),
            sibling_report,
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                run = await execute_agent_program(
                    client,
                    "exercise page input properties and uncertain input isolation",
                )
                report = await read_written_json_object(
                    store_root,
                    ContextId(run.context_id),
                    context="input device run output",
                )
                assert report == {
                    "text": "中文 next",
                    "same_identity": True,
                    "uncertain_kind": "OperationOutcomeUnknown",
                    "sibling_text": "b",
                    "pages": 1,
                }
                steps = await _run_steps(store_root, run)
                input_names = [
                    call.name
                    for call in _recorded_calls(steps)
                    if call.name.startswith(
                        ("browser.keyboard.", "browser.mouse.", "browser.touchscreen.")
                    )
                ]
                assert input_names == [
                    "browser.keyboard.insert_text",
                    "browser.keyboard.down",
                    "browser.keyboard.up",
                    "browser.mouse.move",
                    "browser.mouse.click",
                    "browser.mouse.wheel",
                    "browser.keyboard.insert_text",
                    "browser.keyboard.down",
                    "browser.keyboard.press",
                    "browser.keyboard.press",
                ]
                state = await read_test_context_state(
                    store_root, ContextId(run.context_id)
                )
                presses = [
                    operation
                    for operation in state.operations
                    if str(operation.request.name) == "browser.keyboard.press"
                ]
                assert [operation.outcome.value for operation in presses] == [
                    "outcome_unknown",
                    "succeeded",
                ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only scripted fixture ports and existing page handles are inserted into the fixed browser reuse/navigation observations; browser binaries are prepared before tests.",
)
@pytest.mark.anyio
async def test_a_context_reuses_its_browser_and_pending_wait_across_executions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "browser-context-owner"
    with _PageFixture() as fixture:
        programs = (
            execute_python_turn(
                "Keep the Context's browser page.",
                f"""session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:{fixture.port}/")""",
            ),
            # A subscription keeps the workspace in use, so Perdura does not
            # reclaim it, and its page, between the two executions.
            execute_python_turn(
                "End the initial work.",
                "keep = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))\n{}  # perdura-test: report returned",
            ),
            execute_python_turn(
                "Reuse the same page and start a durable condition.",
                """page_title = await page.title()
condition = page.wait_for_function("window.release === true", timeout=600000)
None""",
            ),
            # The inference ends with the condition still pending.
            "Waiting for the release.",
            # The page meets the condition after this call returns, on its own
            # polling schedule; the next CodeRun reads the condition's result.
            execute_python_turn(
                "Make the condition true on the retained page.",
                'await page.evaluate("window.release = true")\nNone',
            ),
            execute_python_turn(
                "Read the condition's single successful result.",
                """condition_value = await condition
report = {"title": page_title, "value": condition_value["value"]}
"""
                + written_report_return(return_value=True),
            ),
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                    token=http_app_token(app),
                ) as client:
                    created = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="retain a browser through later conversation work",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                            ),
                        ),
                        idempotency_key=IdempotencyKey("browser-context-owner:create"),
                    )
                    assert isinstance(created, Success), created
                    context = created.unwrap()
                    owner = SdkContextId(context.context_id)
                    first = await wait_for_context_completion(client, owner)
                    assert isinstance(first, Success), first
                    before = await view_context(
                        state.services.runtime, ContextId(context.context_id)
                    )
                    # A later Run keeps this same page without a stored
                    # endpoint rule while the instance allows network access.
                    assert first.unwrap().status is RunOutcomeStatus.RETURNED
                    assert before.record.declarations.permissions.rules == ()
                    assert state.services.runtime.state.settings.network
                    for key, text in (
                        ("wait", "reuse the page and wait for its condition"),
                        ("release", "make the retained page condition true"),
                    ):
                        sent = await client.channels.send_message(
                            owner,
                            ChannelId(context.channel_id),
                            MessageRequest(message=text),
                            idempotency_key=IdempotencyKey(
                                f"browser-context-owner:{key}"
                            ),
                        )
                        assert isinstance(sent, Success), sent
                        if key == "wait":
                            parked = await wait_for_context_state(
                                state,
                                context_id=context.context_id,
                                predicate=lambda current: _settled_count(current) >= 3
                                and _idle(current),
                                what="the successor execution to retain its pending browser wait",
                            )
                            third = _settlement(parked, 2)
                            assert third.outcome is CodeRunOutcome.SUCCEEDED, third
                            assert (
                                parked.code_runs[2].inference_id
                                != before.code_runs[-1].inference_id
                            )
                            (pending,) = (
                                item
                                for item in parked.operations
                                if item.returned_handle
                                and str(item.request.name).startswith("browser.")
                            )
                            assert pending.phase is not OperationPhase.SETTLED
                    completed = await wait_for_context_state(
                        state,
                        context_id=context.context_id,
                        predicate=lambda current: _settled_count(current) == 5
                        and _idle(current)
                        and run_outcome(current).status is not RunOutcomeStatus.PENDING,
                        what="the resumed browser wait result to be read",
                    )
                    assert len(completed.code_runs) == 5
                    assert completed.inferences[0] == before.inferences[0]
                    assert all(
                        _settlement(completed, index).outcome
                        is CodeRunOutcome.SUCCEEDED
                        for index in range(5)
                    ), [(item.outcome, item.detail) for item in completed.code_run_ends]
                    (settled_wait,) = (
                        item
                        for item in completed.operations
                        if item.returned_handle
                        and str(item.request.name).startswith("browser.")
                    )
                    assert settled_wait.outcome is OperationOutcome.SUCCEEDED
                    assert await read_written_json_object(
                        store_root,
                        ContextId(context.context_id),
                        context="Context browser follow-up",
                    ) == {"title": "Lane Browser Fixture", "value": True}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only scripted fixture ports and existing browser handles are inserted into the fixed reconfiguration/grant observations; the browser is already installed.",
)
@pytest.mark.anyio
async def test_a_reconfigured_context_rechecks_its_browser_grant_and_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "browser-current-network-grant"
    closed_browsers: list[Browser] = []
    close_browser = Browser.close

    async def observed_close(browser: Browser, *, reason: str | None = None) -> None:
        await close_browser(browser, reason=reason)
        closed_browsers.append(browser)

    monkeypatch.setattr(Browser, "close", observed_close)
    with _PageFixture() as fixture:
        programs = (
            execute_python_turn(
                "Keep a page opened under the initial network grant.",
                f"""session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:{fixture.port}/")""",
            ),
            # A subscription keeps the workspace in use, so Perdura does not
            # reclaim it, and its page, between the two executions.
            execute_python_turn(
                "End the initially authorized work.",
                "keep = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))\n{}  # perdura-test: report returned",
            ),
            execute_python_turn(
                "Attempt navigation after the operator withdrew network access.",
                f"""try:
    await page.goto("http://0.0.0.0:{fixture.port}/revoked")
    report = {{"raised": None, "code": None}}
except OperationFailed as error:
    report = {{"raised": type(error).__name__, "code": str(error.error.code)}}
"""
                + written_report_return(return_value=True),
            ),
        )
        async with scripted_inference(store_root, monkeypatch, programs):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with (
                    Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client,
                    httpx.AsyncClient(
                        base_url="http://perdura.test",
                        transport=transport,
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as dashboard,
                ):
                    created = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="keep a page while its next execution loses network access",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                            ),
                        ),
                        idempotency_key=IdempotencyKey("browser-current-grant:create"),
                    )
                    assert isinstance(created, Success), created
                    context = created.unwrap()
                    owner = SdkContextId(context.context_id)
                    completed = await wait_for_context_completion(client, owner)
                    assert isinstance(completed, Success), completed
                    before = await view_context(
                        state.services.runtime, ContextId(context.context_id)
                    )
                    changed = await dashboard.patch(
                        "/ui-api/v1/settings/instance",
                        json={"execution": {"network": False, "approval": "never"}},
                        headers={
                            "X-Request-ID": "browser-current-grant:revoke",
                            "Idempotency-Key": "browser-current-grant:revoke",
                        },
                    )
                    assert changed.status_code == 200, changed.text
                    sent = await client.channels.send_message(
                        owner,
                        ChannelId(context.channel_id),
                        MessageRequest(message="try the retained browser page again"),
                        idempotency_key=IdempotencyKey(
                            "browser-current-grant:followup"
                        ),
                    )
                    assert isinstance(sent, Success), sent
                    after = await wait_for_context_state(
                        state,
                        context_id=context.context_id,
                        predicate=lambda current: _settled_count(current) >= 3
                        and _idle(current),
                        what="the successor execution to report its network refusal",
                    )
                    assert (
                        after.code_runs[2].inference_id
                        != before.code_runs[-1].inference_id
                    )
                    assert run_outcome(after).status is not RunOutcomeStatus.PENDING
                    assert after.inferences[0] == before.inferences[0]
                    third = _settlement(after, 2)
                    assert third.outcome is CodeRunOutcome.SUCCEEDED, third
                    assert await read_written_json_object(
                        store_root,
                        ContextId(context.context_id),
                        context="retained browser current network grant",
                    ) == {
                        "raised": "OperationFailed",
                        "code": "object_permission_denied",
                    }
                    assert "/revoked" not in fixture.request_paths
                    closed = await client.workspaces.archive(
                        owner,
                        PublicWorkspaceArchiveRequest(
                            expected_revision=after.record.revision
                        ),
                        wait_for_archived=True,
                        idempotency_key=IdempotencyKey("browser-current-grant:close"),
                    )
                    assert isinstance(closed, Success), closed
                    assert len(closed_browsers) == 1
                    assert not closed_browsers[0].is_connected()


class _RetainedNetworkOrigin:
    """Release a browser's second connection only after its source settles."""

    def __init__(self) -> None:
        self.triggered = threading.Event()
        self.release = threading.Event()
        self.received = threading.Event()
        self.step_entered = threading.Event()
        self.release_step = threading.Event()
        self.paths: list[str] = []
        self.values: list[str] = []
        origin = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path)
                origin.paths.append(path.path)
                if path.path == "/trigger":
                    origin.triggered.set()
                    origin.release.wait()
                    body = b"released"
                elif path.path == "/step-barrier":
                    origin.step_entered.set()
                    origin.release_step.wait()
                    body = b"bounded Step barrier released"
                elif path.path == "/probe":
                    body = b'{"answer":42}'
                elif path.path == "/received":
                    origin.values.append(path.query)
                    origin.received.set()
                    body = b"received"
                else:
                    body = b"<html><head><link rel='icon' href='data:,'></head><body>held</body></html>"
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    # Archiving the real Context also closes its held browser.
                    pass

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self.server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc: object):
        self.release.set()
        self.release_step.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class _ObservedBrowserProjection:
    """Observe the real egress refusal without supplying an authority answer."""

    def __init__(
        self,
        delegate: NetworkEgressPort,
        denied: list[NetworkEgressDenied],
        event: anyio.Event,
        port: int,
    ):
        self.delegate = delegate
        self.denied = denied
        self.event = event
        self.port = port

    @property
    def policy(self):
        return self.delegate.policy

    @asynccontextmanager
    async def open_tcp(self, destination: NetworkDestinationRequirement):
        try:
            async with self.delegate.open_tcp(destination) as stream:
                yield stream
        except NetworkEgressDenied as error:
            if destination.host == "0.0.0.0" and destination.port == self.port:
                self.denied.append(error)
                self.event.set()
            raise

    def open_http(self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]):
        return self.delegate.open_http(head, body)

    def open_udp(self, destination: NetworkDestinationRequirement):
        return self.delegate.open_udp(destination)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed prepared-browser event-barrier probes using only the local fixture port and selected lifecycle case; no dependencies or launch environment are changed.",
)
async def _retained_browser_network_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    native_child: bool,
    current_none: bool,
) -> None:
    denied: list[NetworkEgressDenied] = []
    denied_event = anyio.Event()
    project = TaskEgressAuthority.for_host_browser

    def observed_projection(authority: TaskEgressAuthority) -> NetworkEgressPort:
        return _ObservedBrowserProjection(
            project(authority), denied, denied_event, origin.port
        )

    monkeypatch.setattr(TaskEgressAuthority, "for_host_browser", observed_projection)
    with _RetainedNetworkOrigin() as origin:
        scheduled = """() => {
window.probeDone = false;
fetch('/trigger').then(() => fetch('/probe')).then(response => response.json())
.then(value => fetch('/received?value=' + value.answer))
.then(() => { window.probeDone = true; }).catch(() => {});
return true;
}"""
        step_expression = "fetch('/step-barrier').then(response => response.text())"
        setup = (
            ""
            if native_child
            else (
                "step_session = await browser.create()\n"
                "step_page = await step_session.new_page()\n"
                f'await step_page.goto("http://0.0.0.0:{origin.port}/")\n'
                "assert step_session.browser_id != session.browser_id\n"
            )
        )
        tail = (
            'condition = page.wait_for_function("window.probeDone", timeout=600000)\nNone'
            if native_child
            else f"await step_page.evaluate({step_expression!r})\nNone"
        )
        program = execute_python_turn(
            "Keep the browser network source live after its initiating call settles.",
            f"""session = await browser.create()
page = await session.new_page()
await page.goto("http://0.0.0.0:{origin.port}/")
{setup}await page.evaluate({scheduled!r})
{tail}""",
        )
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                program,
                # The inference ends with a reply, so the wait stays available.
                "Keeping the completed wait available.",
                *(("The wait is over.",) if native_child and not current_none else ()),
            ),
        ):
            app = create_test_http_app(tmp_path)
            async with app.router.lifespan_context(app):
                host = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with (
                    Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client,
                    httpx.AsyncClient(
                        base_url="http://perdura.test",
                        transport=transport,
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as dashboard,
                ):
                    created = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="Observe one retained browser connection.",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                                # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                            ),
                        ),
                        idempotency_key=IdempotencyKey("retained-network:create"),
                    )
                    assert isinstance(created, Success), created
                    context = created.unwrap()
                    owner = SdkContextId(context.context_id)
                    try:

                        def expression_of(operation):
                            arguments = operation.request.arguments
                            if not isinstance(arguments, dict):
                                return None
                            named = arguments.get("arguments")
                            return (
                                named.get("expression")
                                if isinstance(named, dict)
                                else None
                            )

                        def source_ready(current):
                            for settled in current.code_run_ends:
                                if settled.outcome is not CodeRunOutcome.SUCCEEDED:
                                    raise AssertionError(
                                        (settled.outcome, settled.detail)
                                    )
                            for fact in current.inference_facts:
                                if fact.error is not None:
                                    raise AssertionError(fact.error)
                            parents = tuple(
                                item
                                for item in current.operations
                                if str(item.request.name)
                                == (
                                    "browser.page.wait_for_function"
                                    if native_child
                                    else "browser.page.evaluate"
                                )
                                and (native_child or expression_of(item) == scheduled)
                            )
                            if len(parents) != 1 or parents[0].outcome is not (
                                None if native_child else OperationOutcome.SUCCEEDED
                            ):
                                return False
                            parent = parents[0]
                            if not isinstance(parent.origin, CodeRunOperationOrigin):
                                return False
                            claim_id = parent.origin.claim_message_id
                            code_settled = any(
                                item.claim.claim_id == claim_id
                                for item in current.code_run_ends
                            )
                            if not native_child:
                                return any(
                                    claim.claim_id == claim_id
                                    for claim in current.running_code
                                ) and any(
                                    item.phase is OperationPhase.EXECUTING
                                    and str(item.request.name)
                                    == "browser.page.evaluate"
                                    and item.origin == parent.origin
                                    and expression_of(item) == step_expression
                                    and isinstance(item.request.arguments, dict)
                                    and isinstance(parent.request.arguments, dict)
                                    and item.request.arguments.get("browser_id")
                                    != parent.request.arguments.get("browser_id")
                                    for item in current.operations
                                )
                            return (
                                code_settled
                                and parent.returned_handle
                                and parent.phase is OperationPhase.EXECUTING
                            )

                        ready = await wait_for_context_state(
                            host,
                            context_id=context.context_id,
                            predicate=source_ready,
                            what="the real browser source to settle while its CodeRun or native wait stays live",
                        )
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            assert await anyio.to_thread.run_sync(
                                origin.triggered.wait, abandon_on_cancel=True
                            )
                        if not native_child:
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                assert await anyio.to_thread.run_sync(
                                    origin.step_entered.wait, abandon_on_cancel=True
                                )
                        assert "/probe" not in origin.paths
                        if native_child:
                            await wait_for_context_state(
                                host,
                                context_id=context.context_id,
                                predicate=parked,
                                what="the inference that began the wait to end",
                            )
                        if current_none:
                            changed = await dashboard.patch(
                                "/ui-api/v1/settings/instance",
                                json={
                                    "execution": {"network": False, "approval": "never"}
                                },
                                headers={
                                    "X-Request-ID": "retained-network:none",
                                    "Idempotency-Key": "retained-network:none",
                                },
                            )
                            assert changed.status_code == 200, changed.text
                        assert source_ready(
                            await view_context(
                                host.services.runtime, ContextId(context.context_id)
                            )
                        )
                        origin.release.set()
                        if current_none:
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                await denied_event.wait()
                            assert denied
                            assert all(
                                isinstance(error.refusal, DeniedPermissionRefusal)
                                for error in denied
                            ), denied
                            assert "/probe" not in origin.paths
                            assert not origin.values
                        else:
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                assert await anyio.to_thread.run_sync(
                                    origin.received.wait, abandon_on_cancel=True
                                )
                            assert origin.paths.count("/probe") == 1
                            assert origin.values == ["value=42"]
                            assert denied == []
                            if native_child:
                                # The inference has ended, so the resident
                                # state holds no history: read the stored one.
                                await _wait_for_stored_state(
                                    tmp_path,
                                    ContextId(context.context_id),
                                    lambda current: any(
                                        item.returned_handle
                                        and item.outcome is OperationOutcome.SUCCEEDED
                                        and str(item.request.name)
                                        == "browser.page.wait_for_function"
                                        for item in current.operations
                                    ),
                                    what="the real browser wait to complete after its network response",
                                )
                                await wait_for_context_state(
                                    host,
                                    context_id=context.context_id,
                                    predicate=lambda current: (
                                        parked(current) and len(current.inferences) == 2
                                    ),
                                    what="the inference that is told the wait ended",
                                )
                        if not native_child:
                            (pinned,) = tuple(
                                item
                                for item in ready.operations
                                if str(item.request.name) == "browser.page.evaluate"
                                and expression_of(item) == scheduled
                            )
                            actual_pinned = (
                                await view_context(
                                    host.services.runtime, ContextId(context.context_id)
                                )
                            ).operation(pinned.operation_id)
                            assert actual_pinned.phase is OperationPhase.SETTLED
                            assert actual_pinned.outcome is OperationOutcome.SUCCEEDED
                            assert actual_pinned.origin == pinned.origin
                            origin.release_step.set()
                            finished = await wait_for_context_state(
                                host,
                                context_id=context.context_id,
                                predicate=lambda current: bool(current.code_run_ends),
                                what="the independent browser's bounded call to finish the original CodeRun",
                            )
                            original = finished.code_run_ends[0]
                            if current_none:
                                # Withdrawing the Context's network changed the
                                # authority the running CodeRun was admitted
                                # under, so that CodeRun was cancelled.
                                assert original.outcome is CodeRunOutcome.CANCELLED, (
                                    original.outcome,
                                    original.detail,
                                )
                                assert "execution authority changed" in (
                                    original.detail
                                ), original.detail
                            else:
                                assert original.outcome is CodeRunOutcome.SUCCEEDED, (
                                    original.outcome,
                                    original.detail,
                                )
                            assert current_none or any(
                                str(item.request.name) == "browser.page.evaluate"
                                and expression_of(item) == step_expression
                                and item.outcome is OperationOutcome.SUCCEEDED
                                for item in finished.operations
                            )
                        current = await view_context(
                            host.services.runtime, ContextId(context.context_id)
                        )
                        assert not any(
                            isinstance(message.content, InteractionRequestContent)
                            and isinstance(message.content.request, ApprovalRequest)
                            and message.content.request.waits_for_decision
                            for message in current.messages
                        )
                        assert (
                            ready.record.permission_goal_epoch
                            == current.record.permission_goal_epoch
                        )
                    finally:
                        origin.release.set()
                        origin.release_step.set()
                        current = await view_context(
                            host.services.runtime, ContextId(context.context_id)
                        )
                        archived = await client.workspaces.archive(
                            owner,
                            PublicWorkspaceArchiveRequest(
                                expected_revision=current.record.revision
                            ),
                            wait_for_archived=True,
                            idempotency_key=IdempotencyKey("retained-network:archive"),
                        )
                        assert isinstance(archived, Success), archived


@pytest.mark.anyio
@pytest.mark.parametrize(
    "current_none", [False, True], ids=["permitted", "current-none"]
)
async def test_a_settled_browser_calls_page_traffic_is_its_sessions_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_none: bool
) -> None:
    await _retained_browser_network_case(
        tmp_path, monkeypatch, native_child=False, current_none=current_none
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "current_none", [False, True], ids=["permitted", "current-none"]
)
async def test_a_real_browser_waits_page_traffic_is_its_sessions_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current_none: bool
) -> None:
    await _retained_browser_network_case(
        tmp_path, monkeypatch, native_child=True, current_none=current_none
    )
