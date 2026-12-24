"""The Locator chain a browser page replays, and the Plugin UI a page reaches.

Scenarios BROWSER-CHAIN-007-FRAME-SCOPE-CONFINES-A-CHAIN and
BROWSER-CHAIN-009-CHAIN-SURVIVES-RESTORE: an iframe of a browser page is reached
with `frame_locator` as in Playwright, and a chain bound to a page fails once the
page is closed. PLUGIN-UI-002 and PLUGIN-UI-003: a page that navigates to the
reserved Plugin UI URL receives the app in its own browser session.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.browser_runtime import (
    BrowserRuntime,
    browser_call_not_finished_type,
    create_browser_driver,
)
from helpers.network_egress import (
    TransportBackedEgress,
)
from helpers.network_object_admission import (
    EndpointPolicyAdmission,
    endpoint_authority,
    endpoint_rule,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.tool_permission_enforcement import registration_of
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDestinationRequirement,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.ui import (
    PluginUiResponse,
    PluginUiTarget,
    PluginUiUnavailable,
    plugin_ui_url,
)
from perdura.abi.tool.results import KernelError
from perdura.infra.runtime.sandbox import network_egress as native_egress
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
)

_FRAME_ADDRESS = ("192.0.2.80",)
_FRAME_DESTINATION = NetworkDestinationRequirement(host="frame.test", port=80)


class _FrameAuthority(TaskEgressAuthority):
    """Use the real Host projection with only DNS/transport replaced by an origin."""

    async def _pin(
        self,
        destination: NetworkDestinationRequirement,
        port: int,
        *,
        socket_type: socket.SocketKind = socket.SOCK_STREAM,
    ) -> tuple[str, ...]:
        assert destination == _FRAME_DESTINATION
        assert port == 80
        assert socket_type == socket.SOCK_STREAM
        return _FRAME_ADDRESS


def _frame_egress() -> TaskEgressAuthority:
    rule = endpoint_rule("frame.test", 80, namespace=NetworkNamespace.HOST)
    return _FrameAuthority(
        admission=EndpointPolicyAdmission((rule,)),
        instance_id=rule.object.instance_id,
    )


@pytest.fixture(autouse=True)
def _frame_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    original = native_egress.connect_tcp
    transport = TransportBackedEgress(httpx.MockTransport(_static_frame_response))

    @asynccontextmanager
    async def connect(
        addresses: tuple[str, ...],
        port: int,
        *,
        policy: NetworkStreamPolicy,
        proxy: TaskEgressUpstreamProxy | None = None,
    ) -> AsyncIterator[NetworkByteStream]:
        if addresses == _FRAME_ADDRESS:
            assert port == 80
            assert proxy is None
            async with transport.open_tcp(_FRAME_DESTINATION) as stream:
                yield stream
        else:
            async with original(addresses, port, policy=policy, proxy=proxy) as stream:
                yield stream

    monkeypatch.setattr(native_egress, "connect_tcp", connect)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheme", ["file", "data", "blob", "about", "srcdoc", "privileged"]
)
async def test_browser_navigation_refuses_non_http_documents(
    tmp_path: Path, scheme: str
) -> None:
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-scheme-refusal")
    context.run_id = RunId("run-browser-scheme-refusal")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        page = await _open(driver, context, browser_id, "http://frame.test/parent")
        canary = tmp_path / "host-canary.html"
        canary.write_text("<title>Host file must stay unread</title>")
        urls = {
            "file": canary.as_uri(),
            "data": "data:text/html,<title>inline</title>",
            "about": "about:blank",
            "srcdoc": "about:srcdoc",
            "privileged": "chrome://version",
        }
        if scheme == "blob":
            url = await _page_call(
                driver,
                context,
                "evaluate",
                page,
                expression="URL.createObjectURL(new Blob(['<title>memory</title>'], {type: 'text/html'}))",
            )
        else:
            url = urls[scheme]
        with pytest.raises(KernelError):
            await _page_call(driver, context, "goto", page, url=url)
        assert await _page_call(driver, context, "title", page) == ""
    finally:
        await driver.browser_close(created, context)


@pytest.mark.asyncio
async def test_a_blank_page_cannot_follow_a_link_to_host_file_bytes(
    tmp_path: Path,
) -> None:
    canary = tmp_path / "browser-host-canary.html"
    canary.write_text("<title>Private Host file</title>")
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-file-link")
    context.run_id = RunId("run-browser-file-link")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    try:
        opened = await driver.browser_new_page(created, context)
        page = {**created, "page_id": str(opened["value"])}
        await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="url => { const link = document.createElement('a'); link.id = 'host-file'; link.href = url; link.textContent = 'Open'; document.body.append(link); }",
            arg=canary.as_uri(),
        )
        await _call(
            driver,
            context,
            "click",
            page,
            [("locator", {"selector": "#host-file"})],
        )
        assert await _page_call(driver, context, "title", page) == ""
    finally:
        await driver.browser_close(created, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["evaluate", "click", "iframe", "popup"])
async def test_page_driven_non_http_documents_are_refused(entry: str) -> None:
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-document-refusal")
    context.run_id = RunId("run-browser-document-refusal")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    try:
        page = await _open(
            driver, context, str(created["browser_id"]), "http://frame.test/parent"
        )
        blob = await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="URL.createObjectURL(new Blob(['<title>memory document</title>'], {type: 'text/html'}))",
        )
        expressions = {
            "evaluate": "url => new Promise(() => { window.location.href = url; })",
            "iframe": "url => new Promise(resolve => { const frame = document.createElement('iframe'); frame.src = 'data:text/html,<title>inline frame</title>'; frame.onload = () => resolve(true); document.body.append(frame); })",
            "popup": "url => new Promise(() => { window.open(url); })",
        }
        with pytest.raises(KernelError):
            if entry == "click":
                await _page_call(
                    driver,
                    context,
                    "evaluate",
                    page,
                    expression="url => { const link = document.createElement('a'); link.id = 'memory-link'; link.href = url; link.textContent = 'Open'; document.body.append(link); }",
                    arg=blob,
                )
                await _call(
                    driver,
                    context,
                    "click",
                    page,
                    [("locator", {"selector": "#memory-link"})],
                )
            else:
                await _page_call(
                    driver,
                    context,
                    "evaluate",
                    page,
                    expression=expressions[entry],
                    arg=blob,
                )
    finally:
        await driver.browser_close(created, context)


@pytest.mark.asyncio
async def test_data_and_blob_images_remain_same_page_subresources() -> None:
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-memory-images")
    context.run_id = RunId("run-browser-memory-images")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    try:
        page = await _open(
            driver, context, str(created["browser_id"]), "http://frame.test/parent"
        )
        dimensions = await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="""async () => {
            const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="3"/>';
            const urls = ['data:image/svg+xml,' + encodeURIComponent(svg), URL.createObjectURL(new Blob([svg], {type: 'image/svg+xml'}))];
            return await Promise.all(urls.map(async url => { const image = new Image(); image.src = url; document.body.append(image); await image.decode(); return [image.naturalWidth, image.naturalHeight]; }));
        }""",
        )
        assert dimensions == [[2, 3], [2, 3]]
    finally:
        await driver.browser_close(created, context)


@pytest.mark.asyncio
async def test_srcdoc_subframe_remains_same_page_content() -> None:
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-srcdoc")
    context.run_id = RunId("run-browser-srcdoc")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    try:
        page = await _open(
            driver, context, str(created["browser_id"]), "http://frame.test/parent"
        )
        text = await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="""async () => {
            const frame = document.createElement('iframe');
            frame.srcdoc = '<button>Inline page content</button>';
            const loaded = new Promise(resolve => { frame.onload = resolve; });
            document.body.append(frame);
            await loaded;
            return frame.contentDocument.querySelector('button').textContent;
        }""",
        )
        assert text == "Inline page content"
        assert (
            await _call(
                driver,
                context,
                "text_content",
                page,
                [
                    ("frame_locator", {"selector": "iframe:last-of-type"}),
                    ("get_by_role", {"role": "button"}),
                ],
            )
            == "Inline page content"
        )
    finally:
        await driver.browser_close(created, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["ws", "wss"])
async def test_websockets_are_refused_before_an_origin_connection(scheme: str) -> None:
    connections: list[bool] = []

    async def accept(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connections.append(True)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(accept, "0.0.0.0", 0)
    port = int(server.sockets[0].getsockname()[1])
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-websocket-refusal")
    context.run_id = RunId("run-browser-websocket-refusal")
    context.deadline = actor_test_deadline()
    context.network_egress = endpoint_authority(
        rules=(
            _network_permission(
                NetworkDestinationRequirement(host="0.0.0.0", port=port)
            ),
        ),
    )
    created = await driver.browser_create({}, context)
    try:
        opened = await driver.browser_new_page(created, context)
        page = {**created, "page_id": str(opened["value"])}
        code = await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="url => new Promise(resolve => { const socket = new WebSocket(url); socket.onclose = event => resolve(event.code); })",
            arg=f"{scheme}://0.0.0.0:{port}/socket",
        )
        assert code == 1008
        assert connections == []
    finally:
        await driver.browser_close(created, context)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_webrtc_cannot_gather_non_proxied_udp_candidates() -> None:
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-browser-webrtc-refusal")
    context.run_id = RunId("run-browser-webrtc-refusal")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    try:
        opened = await driver.browser_new_page(created, context)
        page = {**created, "page_id": str(opened["value"])}
        protocols = await _page_call(
            driver,
            context,
            "evaluate",
            page,
            expression="""async () => {
            const peer = new RTCPeerConnection({iceServers: []});
            const candidates = [];
            peer.onicecandidate = event => { if (event.candidate) candidates.push(event.candidate.protocol); };
            peer.createDataChannel('probe');
            const gathered = new Promise(resolve => { peer.onicegatheringstatechange = () => { if (peer.iceGatheringState === 'complete') resolve(); }; });
            await peer.setLocalDescription(await peer.createOffer());
            await gathered;
            peer.close();
            return candidates;
        }""",
        )
        assert protocols == []
    finally:
        await driver.browser_close(created, context)


BrowserCallNotFinished = browser_call_not_finished_type()

_PARENT_HTML = b"""<!doctype html>
<html>
  <body>
    <iframe aria-label="Calculator frame" src="/child"></iframe>
  </body>
</html>
"""

_SCOPED_HTML = b"""<!doctype html>
<html>
  <body>
    <div id="sidebar"><button id="side">SideOnly</button></div>
    <div id="main"><button id="main-btn">MainOnly</button></div>
  </body>
</html>
"""

_CHILD_HTML = b"""<!doctype html>
<html>
  <body>
    <label>Expression <input id="expression"></label>
    <button id="calculate">Calculate</button>
    <output data-testid="result"></output>
    <script>
      document.getElementById("calculate").addEventListener("click", () => {
        document.querySelector('[data-testid="result"]').textContent =
          document.getElementById("expression").value;
      });
    </script>
  </body>
</html>
"""


_PLUGIN_ASSET_PATH = "/_app/assets/dashboard/index.html"
_PLUGIN_FRAME_TITLE = "Calculator Workbench"
# Long enough that the element is attached well before its child document
# commits, which is the ordering a loaded machine produces on its own.
_PLUGIN_ASSET_DELAY_SECONDS = 1.5

_PLUGIN_SHELL_HTML = f"""<!doctype html>
<html>
  <body>
    <script>
      window.addEventListener("load", () => {{
        const frame = document.createElement("iframe");
        frame.className = "dashboard-frame";
        frame.title = {_PLUGIN_FRAME_TITLE!r};
        frame.src = {_PLUGIN_ASSET_PATH!r};
        document.body.appendChild(frame);
      }});
    </script>
  </body>
</html>
""".encode()

_PLUGIN_ASSET_HTML = b"""<!doctype html>
<html>
  <body>
    <output data-testid="plugin-asset">calculator workbench</output>
  </body>
</html>
"""


def _network_permission(
    destination: NetworkDestinationRequirement,
) -> ObjectPermissionRule:
    if destination.port is None:
        raise ValueError("Browser authority requires the allocated concrete port")
    return endpoint_rule(
        destination.host, destination.port, namespace=NetworkNamespace.HOST
    )


def _refused_requirements(
    error: NetworkEgressDenied,
) -> tuple[PermissionRequirement, ...]:
    assert error.refusal is not None
    return error.refusal.requirements


def _static_frame_response(request: httpx.Request) -> httpx.Response:
    if request.method != "GET":
        raise ValueError(
            "test_browser_scope_public_contract.py:_static_frame_response: expected "
            f"GET; method={request.method!r} url={str(request.url)!r}"
        )
    path = urlsplit(str(request.url)).path
    if path == "/child":
        body = _CHILD_HTML
    elif path == "/scoped":
        body = _SCOPED_HTML
    else:
        body = _PARENT_HTML
    return httpx.Response(
        200,
        request=request,
        headers={"content-type": "text/html; charset=utf-8"},
        content=body,
    )


async def _call(
    driver: BrowserRuntime,
    context: MagicMock,
    member: str,
    identity: dict[str, object],
    steps: list[tuple[str, dict[str, object]]],
    **arguments: object,
) -> object:
    """One Locator member, as the sandbox would send it to the Host."""
    registration = registration_of(driver.ops(), f"browser.locator.{member}")
    answer = await registration.provider(
        {
            **identity,
            "chain": {
                "steps": [
                    {"method": method, "kwargs": kwargs} for method, kwargs in steps
                ]
            },
            "arguments": arguments,
        },
        context,
    )
    assert isinstance(answer, dict)
    return answer["value"]


async def _page_call(
    driver: BrowserRuntime,
    context: MagicMock,
    member: str,
    identity: dict[str, object],
    **arguments: object,
) -> object:
    """One Page member, as the sandbox would send it to the Host."""
    registration = registration_of(driver.ops(), f"browser.page.{member}")
    answer = await registration.provider(
        {**identity, "arguments": arguments},
        context,
    )
    assert isinstance(answer, dict)
    return answer["value"]


async def _result_text(
    driver: BrowserRuntime,
    context: MagicMock,
    page: dict[str, object],
    expected: str,
    *,
    timeout: float,
) -> str:
    """Poll the inline text read until `#result` shows `expected`.

    `locator.wait_for` starts a durable BrowserWaitHandle. These observations
    only need the text the page has already rendered.
    """

    locator = [("locator", {"selector": "#result"})]
    started = asyncio.get_running_loop().time()
    last: object = None
    while asyncio.get_running_loop().time() - started < timeout:
        last = await _call(driver, context, "text_content", page, locator)
        if last == expected:
            return str(last)
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"#result did not become {expected!r} within {timeout}s; last={last!r}"
    )


async def _eventually_text(
    driver: BrowserRuntime,
    context: MagicMock,
    page: dict[str, object],
    steps: list[tuple[str, dict[str, object]]],
    *,
    timeout: float = 15,
) -> object:
    """Read an element's text once it exists.

    One inline read is bounded by the Step, which is shorter than the child
    document is made to take; waiting longer is `locator.wait_for` and a Mailbox
    wake, which needs the execution-bound operation port these tests do not run.
    """

    started = asyncio.get_running_loop().time()
    while True:
        try:
            return await _call(driver, context, "text_content", page, steps)
        except BrowserCallNotFinished:
            if asyncio.get_running_loop().time() - started > timeout:
                raise
            await asyncio.sleep(0.1)


async def _open(
    driver: BrowserRuntime, context: MagicMock, browser_id: str, url: str
) -> dict[str, object]:
    """A blank page taken to `url`, as `new_page()` then `goto(url)` do."""
    opened = await driver.browser_new_page({"browser_id": browser_id}, context)
    page = {"browser_id": browser_id, "page_id": str(opened["value"])}
    await _page_call(driver, context, "goto", page, url=url)
    return page


@pytest.mark.asyncio
async def test_frame_locator_reaches_an_iframe_of_a_browser_page_as_in_playwright() -> (
    None
):
    """BROWSER-CHAIN-007: `page.frame_locator(...)` chains into the iframe."""
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-frame-locator")
    context.run_id = RunId("run-frame-locator")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        page = await _open(driver, context, browser_id, "http://frame.test/parent")
        inside = [("frame_locator", {"selector": "iframe"})]
        result = [*inside, ("get_by_test_id", {"test_id": "result"})]

        await _call(
            driver,
            context,
            "fill",
            page,
            [*inside, ("get_by_label", {"text": "Expression"})],
            value="bounded result",
        )
        await _call(
            driver,
            context,
            "click",
            page,
            [*inside, ("get_by_role", {"role": "button", "name": "Calculate"})],
        )

        assert await _call(driver, context, "text_content", page, result) == (
            "bounded result"
        )
        # The parent page does not hold what is inside the iframe.
        assert (
            await _call(
                driver,
                context,
                "count",
                page,
                [("get_by_role", {"role": "button", "name": "Calculate"})],
            )
            == 0
        )
        # A chain that ends at the frame itself is not a locator of an element.
        with pytest.raises(ValueError, match="FrameLocator has no click"):
            await _call(driver, context, "click", page, inside)

    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_page_snapshot_includes_iframe_content_and_an_element_snapshot_is_not_the_page() -> (
    None
):
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-snapshot-scope")
    context.run_id = RunId("run-snapshot-scope")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        parent_page = await _open(
            driver, context, browser_id, "http://frame.test/parent"
        )
        parent_content = await _page_call(
            driver, context, "aria_snapshot", parent_page, mode="ai"
        )
        assert isinstance(parent_content, str)
        assert "iframe" in parent_content
        assert 'button "Calculate"' in parent_content

        scoped_page = await _open(
            driver, context, browser_id, "http://frame.test/scoped"
        )
        whole_content = await _page_call(
            driver, context, "aria_snapshot", scoped_page, mode="ai"
        )
        assert isinstance(whole_content, str)
        sidebar_content = await _call(
            driver,
            context,
            "aria_snapshot",
            scoped_page,
            [("locator", {"selector": "#sidebar"})],
            mode="ai",
        )
        assert isinstance(sidebar_content, str)
        buttons = ("SideOnly", "MainOnly")
        assert {name: name in whole_content for name in buttons} == {
            "SideOnly": True,
            "MainOnly": True,
        }
        assert {name: name in sidebar_content for name in buttons} == {
            "SideOnly": True,
            "MainOnly": False,
        }
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_a_chain_bound_to_a_closed_page_fails_and_a_sibling_page_is_unaffected() -> (
    None
):
    """BROWSER-CHAIN-009: a chain is used from its recorded identity, and fails
    once the page it names is closed."""
    driver = create_browser_driver()
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-chain-sibling")
    context.run_id = RunId("run-chain-sibling")
    context.deadline = actor_test_deadline()
    context.network_egress = _frame_egress()
    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        first_page = await _open(
            driver, context, browser_id, "http://frame.test/parent"
        )
        second_page = await _open(
            driver, context, browser_id, "http://frame.test/parent"
        )
        steps = [
            ("frame_locator", {"selector": "iframe"}),
            ("locator", {"selector_or_locator": "button"}),
        ]
        assert await _call(driver, context, "count", first_page, steps) == 1

        await _page_call(driver, context, "close", first_page)

        with pytest.raises(RuntimeError, match="no longer held"):
            await _call(driver, context, "count", first_page, steps)
        assert await _call(driver, context, "count", second_page, steps) == 1
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


_RESERVED_URL = plugin_ui_url(PluginName("calculator"), PluginVersion("0.1.0"))
_DASHBOARD_URL = "http://frame.test/dashboard?view=context-plugin-ui"
_DASHBOARD_ORIGIN = NetworkDestinationRequirement(host="frame.test", port=80)


class _StubPluginUi:
    """The Host's answer for one Plugin UI, and what it was asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[ContextId, RunId | None, PluginName, PluginVersion]] = []

    async def resolve(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        name: PluginName,
        version: PluginVersion,
    ) -> PluginUiTarget:
        self.asked.append((context_id, run_id, name, version))
        if name != "calculator":
            raise PluginUiUnavailable(f"no Plugin app named {name!r}")
        if version != "0.1.0" or context_id != "context-plugin-ui":
            raise PluginUiUnavailable("Plugin UI is unavailable")
        return PluginUiTarget(MessageId("activation"), PluginContentDigest("a" * 64))

    async def respond(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        name: PluginName,
        version: PluginVersion,
        target: PluginUiTarget,
        method: str,
        path: str,
        body: bytes | None,
        entry: bool,
        is_current: Callable[[], bool],
    ) -> PluginUiResponse:
        if entry:
            return PluginUiResponse(_PLUGIN_SHELL_HTML, "text/html")
        if method == "GET" and path == _PLUGIN_ASSET_PATH:
            await asyncio.sleep(_PLUGIN_ASSET_DELAY_SECONDS)
            return PluginUiResponse(_PLUGIN_ASSET_HTML, "text/html")
        raise PluginUiUnavailable("Plugin UI resource is unavailable")


def _a_run_that_holds_no_network_permission(run_id: str) -> MagicMock:
    context = MagicMock(spec=StepKernelCtx)
    context.context_id = ContextId("context-plugin-ui")
    context.run_id = RunId(run_id)
    context.deadline = actor_test_deadline()
    context.network_egress = endpoint_authority(network=False)
    return context


async def _goto(
    driver: BrowserRuntime,
    context: MagicMock,
    browser_id: str,
    url: str,
) -> dict[str, object]:
    """A blank page taken to `url`; the page's report after the navigation."""
    opened = await driver.browser_new_page({"browser_id": browser_id}, context)
    page = {"browser_id": browser_id, "page_id": str(opened["value"])}
    registration = registration_of(driver.ops(), "browser.page.goto")
    answer = await registration.provider(
        {**page, "arguments": {"url": url}},
        context,
    )
    assert isinstance(answer, dict)
    reported = answer["page"]
    assert isinstance(reported, dict)
    return {**page, "url": reported["url"]}


@pytest.mark.asyncio
async def test_the_reserved_url_renders_the_app_in_its_plugin_frame() -> None:
    """PLUGIN-UI-002: the Plugin frame is an iframe of the workbench page.

    The Dashboard shell mounts its iframe after its own load event and the child
    document arrives later, so the frame is attached before it holds a document;
    Playwright's own locator wait is what makes the read below a statement about
    the Plugin and not about scheduling.
    """
    plugin_ui = _StubPluginUi()
    driver = create_browser_driver()
    driver.bind_plugin_ui(plugin_ui)
    context = _a_run_that_holds_no_network_permission("run-plugin-ui")

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        page = await _goto(driver, context, browser_id, _RESERVED_URL)

        assert page["url"] == _RESERVED_URL
        assert plugin_ui.asked == [
            (
                ContextId("context-plugin-ui"),
                RunId("run-plugin-ui"),
                PluginName("calculator"),
                PluginVersion("0.1.0"),
            )
        ]
        in_frame = [("frame_locator", {"selector": "iframe.dashboard-frame"})]
        asset = [*in_frame, ("get_by_test_id", {"test_id": "plugin-asset"})]
        assert await _eventually_text(driver, context, page, asset) == (
            "calculator workbench"
        )
        # The workbench page holds the frame; the frame's own document does not.
        assert (
            await _call(
                driver,
                context,
                "count",
                page,
                [("locator", {"selector": "iframe.dashboard-frame"})],
            )
            == 1
        )
        assert (
            await _call(
                driver,
                context,
                "count",
                page,
                [*in_frame, ("locator", {"selector_or_locator": "iframe"})],
            )
            == 0
        )
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


_HELD_SHELL_HTML = f"""<!doctype html>
<html>
  <body>
    <input id="note">
    <iframe class="dashboard-frame" src={_PLUGIN_ASSET_PATH!r}></iframe>
  </body>
</html>
""".encode()


class _HeldAssetPluginUi(_StubPluginUi):
    """The workbench shell at once; its framed app only when the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.asset_requested = asyncio.Event()
        self.release_asset = asyncio.Event()

    async def respond(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
        name: PluginName,
        version: PluginVersion,
        target: PluginUiTarget,
        method: str,
        path: str,
        body: bytes | None,
        entry: bool,
        is_current: Callable[[], bool],
    ) -> PluginUiResponse:
        del context_id, run_id, name, version, target, body, is_current
        if entry:
            return PluginUiResponse(_HELD_SHELL_HTML, "text/html")
        if method == "GET" and path == _PLUGIN_ASSET_PATH:
            self.asset_requested.set()
            await self.release_asset.wait()
            return PluginUiResponse(_PLUGIN_ASSET_HTML, "text/html")
        raise PluginUiUnavailable("Plugin UI resource is unavailable")


@pytest.mark.asyncio
async def test_a_page_whose_frame_is_still_loading_accepts_a_prepared_action() -> None:
    """A frame attached before its document commits names no destination yet.

    The shell's iframe has asked for its document and holds none, which is what
    a busy machine shows an Agent that acts on the page right after `goto`.
    """
    plugin_ui = _HeldAssetPluginUi()
    driver = create_browser_driver()
    driver.bind_plugin_ui(plugin_ui)
    context = _a_run_that_holds_no_network_permission("run-plugin-ui-loading")
    context.instance_id = LOCAL_INSTANCE_ID

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        opened = await driver.browser_new_page({"browser_id": browser_id}, context)
        page = {"browser_id": browser_id, "page_id": str(opened["value"])}
        await _page_call(
            driver, context, "goto", page, url=_RESERVED_URL, wait_until="commit"
        )
        await plugin_ui.asset_requested.wait()

        fill = registration_of(driver.ops(), "browser.locator.fill")
        assert fill.prepare is not None
        prepared = await fill.prepare(
            {
                **page,
                "chain": {
                    "steps": [{"method": "locator", "kwargs": {"selector": "#note"}}]
                },
                "arguments": {"value": "typed while the app loads"},
            },
            context,
        )
        await prepared.invoke(context)
        assert (
            await _call(
                driver,
                context,
                "input_value",
                page,
                [("locator", {"selector": "#note"})],
            )
            == "typed while the app loads"
        )
    finally:
        plugin_ui.release_asset.set()
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_a_session_that_opened_a_plugin_ui_is_refused_the_operator_routes() -> (
    None
):
    """PLUGIN-UI-003: the origin answers the Plugin UI and nothing else.

    The same page that loaded the workbench asks the Public and Dashboard planes
    for routes that change state, and the Host's origin never sees them.
    """
    driver = create_browser_driver()
    driver.bind_plugin_ui(_StubPluginUi())
    context = _a_run_that_holds_no_network_permission("run-plugin-ui-routes")

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        page = await _goto(driver, context, browser_id, _RESERVED_URL)

        async def fetched(method: str, path: str) -> object:
            return await _page_call(
                driver,
                context,
                "evaluate",
                page,
                expression=(
                    f"() => fetch({path!r}, "
                    f"{{method: {method!r}}}).then("
                    "(response) => response.status, () => 'refused')"
                ),
            )

        assert await fetched("GET", _PLUGIN_ASSET_PATH) == 200
        assert await fetched("POST", "/ui-api/v1/setup/config") == 404
        assert (
            await fetched(
                "POST",
                "/api/v1/contexts/context-plugin-ui/runs/run-plugin-ui:cancel",
            )
            == 404
        )
        assert await fetched("GET", "/ui-api/v1/settings/instance") == 404
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_a_name_the_host_cannot_resolve_is_refused_with_its_reason() -> None:
    driver = create_browser_driver()
    driver.bind_plugin_ui(_StubPluginUi())
    context = _a_run_that_holds_no_network_permission("run-plugin-ui-refused")

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        with pytest.raises(PluginUiUnavailable):
            await _goto(
                driver,
                context,
                browser_id,
                plugin_ui_url(PluginName("absent"), PluginVersion("0.1.0")),
            )
        with pytest.raises(PluginUiUnavailable):
            await _goto(
                driver, context, browser_id, "http://plugin-ui.perdura.invalid/only"
            )
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_a_browser_opened_without_a_resolver_refuses_the_reserved_host() -> None:
    driver = create_browser_driver()
    context = _a_run_that_holds_no_network_permission("run-plugin-ui-unbound")

    created = await driver.browser_create({}, context)
    browser_id = str(created["browser_id"])
    try:
        with pytest.raises(PluginUiUnavailable):
            await _goto(driver, context, browser_id, _RESERVED_URL)
    finally:
        await driver.browser_close({"browser_id": browser_id}, context)


@pytest.mark.asyncio
async def test_opening_reserved_origin_does_not_grant_dashboard_egress() -> None:
    """PLUGIN-UI-003: opening the reserved app preserves network admission."""
    driver = create_browser_driver()
    driver.bind_plugin_ui(_StubPluginUi())
    resolving = _a_run_that_holds_no_network_permission("run-resolves")
    bystander = _a_run_that_holds_no_network_permission("run-bystander")

    resolved = await driver.browser_create({}, resolving)
    resolving_id = str(resolved["browser_id"])
    other = await driver.browser_create({}, bystander)
    bystander_id = str(other["browser_id"])
    try:
        await _goto(driver, resolving, resolving_id, _RESERVED_URL)

        # Another origin is still the Run's own decision.
        with pytest.raises(NetworkEgressDenied) as other_origin:
            await _goto(driver, resolving, resolving_id, "http://elsewhere.test/x")
        [requested] = _refused_requirements(other_origin.value)
        assert (
            requested.object
            == _network_permission(
                NetworkDestinationRequirement(host="elsewhere.test", port=80)
            ).object
        )
        assert requested.level is PermissionLevel.READ_WRITE
        with pytest.raises(NetworkEgressDenied):
            await _goto(driver, resolving, resolving_id, _DASHBOARD_URL)

        with pytest.raises(NetworkEgressDenied) as without_grant:
            await _goto(driver, bystander, bystander_id, _DASHBOARD_URL)
        [requested] = _refused_requirements(without_grant.value)
        assert requested.object == _network_permission(_DASHBOARD_ORIGIN).object
        assert requested.level is PermissionLevel.READ_WRITE
    finally:
        await driver.browser_close({"browser_id": resolving_id}, resolving)
        await driver.browser_close({"browser_id": bystander_id}, bystander)


@pytest.mark.asyncio
async def test_browser_delivers_sse_before_body_completion_and_close_drains_it() -> (
    None
):
    """A live browser consumes an open response instead of waiting for EOF."""

    with StreamingOrigin() as origin:
        authority = endpoint_authority(
            rules=(
                _network_permission(
                    NetworkDestinationRequirement(host=origin.host, port=origin.port)
                ),
            ),
            policy=NetworkStreamPolicy(
                connect_timeout_seconds=5.0,
                idle_timeout_seconds=0.5,
                header_bytes=DEFAULT_NETWORK_STREAM_POLICY.header_bytes,
                queue_depth=DEFAULT_NETWORK_STREAM_POLICY.queue_depth,
                block_bytes=DEFAULT_NETWORK_STREAM_POLICY.block_bytes,
            ),
        )
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = ContextId("context-browser-sse")
        context.run_id = RunId("run-browser-sse")
        context.deadline = actor_test_deadline()
        context.network_egress = authority
        driver = create_browser_driver()

        created = await driver.browser_create({}, context)
        browser_id = str(created["browser_id"])
        page = await _open(driver, context, browser_id, origin.url("/sse-page"))
        try:
            text = await _result_text(
                driver,
                context,
                page,
                "opening",
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            assert not origin.release.is_set()
        finally:
            await driver.browser_close({"browser_id": browser_id}, context)
        assert text == "opening"


@pytest.mark.asyncio
async def test_browser_delivers_a_forty_megabyte_response_without_a_body_ceiling() -> (
    None
):
    with StreamingOrigin() as origin:
        authority = endpoint_authority(
            rules=(
                _network_permission(
                    NetworkDestinationRequirement(host=origin.host, port=origin.port)
                ),
            ),
        )
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = ContextId("context-browser-large-response")
        context.run_id = RunId("run-browser-large-response")
        context.deadline = actor_test_deadline()
        context.network_egress = authority
        driver = create_browser_driver()

        created = await driver.browser_create({}, context)
        browser_id = str(created["browser_id"])
        page = await _open(driver, context, browser_id, origin.url("/large-page"))
        try:
            text = await _result_text(
                driver,
                context,
                page,
                "41943040",
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
        finally:
            await driver.browser_close({"browser_id": browser_id}, context)
        assert text == "41943040"


@pytest.mark.asyncio
async def test_browser_create_preserves_the_exact_network_denial() -> None:
    with StreamingOrigin() as origin:
        context = MagicMock(spec=StepKernelCtx)
        context.context_id = ContextId("context-browser-denial")
        context.run_id = RunId("run-browser-denial")
        context.deadline = actor_test_deadline()
        context.network_egress = endpoint_authority(network=False)

        driver = create_browser_driver()
        created = await driver.browser_create({}, context)
        try:
            with pytest.raises(NetworkEgressDenied) as failure:
                await _open(
                    driver, context, str(created["browser_id"]), origin.url("/hello")
                )
        finally:
            await driver.browser_close(created, context)

    [request] = _refused_requirements(failure.value)
    assert (
        request.object
        == _network_permission(
            NetworkDestinationRequirement(host=origin.host, port=origin.port)
        ).object
    )
    assert request.level is PermissionLevel.READ_WRITE


pytestmark = pytest.mark.contract_family("runtime.browser")
