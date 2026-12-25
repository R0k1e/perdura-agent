"""BrowserDriver — Playwright-based browser automation VFS resource.

Provides a file-descriptor-backed interface to a Playwright browser session.
Each open() call launches a new browser instance and returns an FD. Every call the
Agent makes on a page or a locator is one kernel operation per Playwright member,
registered from the generated surface and served by `_call_member`.
close() tears down the page, browser, and Playwright process.

Dependency boundary: Playwright is an optional browser dependency loaded only
when a browser resource is opened.

connect_id path: when args contains "connect_id", the driver looks up
the existing BrowserResource by that browser_id and returns it.  If the
session is no longer alive the driver rebuilds it (headless, no initial
URL) and registers the new resource under the original browser_id.
"""

from __future__ import annotations

import asyncio
import errno
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, AsyncExitStack, contextmanager
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable
from urllib.parse import urlsplit

import anyio
import icontract
from loguru import logger
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    FailureClause,
    call_label,
    call_outcome_sentence,
    stated_text_sentence,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.execution.network_proxy import StreamingProxyConnection
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import (
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeUnknown,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import (
    SyscallBudget,
    SyscallCeiling,
    SyscallEnforcement,
)
from perdura.abi.execution.verified_route import RefusalKind
from perdura.abi.json import JsonObject, JsonValue, validate_json_value
from perdura.abi.plugin.browser import (
    BROWSER_TOOL_MODULE,
    BrowserBackend,
    BrowserConfig,
    BrowserSessionEnded,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PermissionTargetEvidence,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.implementation import (
    PluginImplementationReference,
    PluginImplementationResolver,
)
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.network_permission import (
    HeldEndpointEgressPort,
    HeldEndpoints,
    HostBrowserEgressProjectionPort,
    ResourceNetworkEgressPort,
    refuse_unaddressable_destination,
)
from perdura.abi.plugin.permission import (
    BrowserWorkspacePermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PageAction,
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.abi.plugin.resource_driver import (
    FDResource,
    HeldResource,
    ResourceDriver,
)
from perdura.abi.plugin.secret_boundary import boundary_credentials, filled_arguments
from perdura.abi.plugin.security import (
    SecretMaskedError,
    secret_mask,
)
from perdura.abi.plugin.ui import (
    PLUGIN_UI_HOST,
    PluginUiResolver,
    PluginUiUnavailable,
    parse_plugin_ui_url,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle_ready import (
    BrowserWaitIdentity,
    BrowserWaitKind,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
from perdura.abi.tool.handle_status import SessionState
from perdura.plugins.builtin.browser.browser import BrowserSession, PageHandle
from perdura.plugins.builtin.browser.browser_preparation import (
    BrowserCall,
    BrowserCallWire,
    BrowserCreate,
    BrowserSessionCall,
    BrowserSessionMethodWire,
)
from perdura.plugins.builtin.browser.input_devices import INPUT_HANDLE_CLASSES
from perdura.plugins.builtin.browser.launched_processes import LaunchedProcesses
from perdura.plugins.builtin.browser.locator_chain import (
    parse_chain,
    parse_wire_arguments,
)
from perdura.plugins.builtin.browser.locator_handle import LocatorHandle
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMember,
    LocatorMemberKind,
    PermissionClass,
    ResultAdapter,
    bind_member_arguments,
)
from perdura.plugins.builtin.browser.locator_surface import (
    KEYBOARD_MEMBERS,
    LOCATOR_MEMBERS,
    MOUSE_MEMBERS,
    PAGE_MEMBERS,
    SESSION_MEMBERS,
    TOUCHSCREEN_MEMBERS,
)
from perdura.plugins.builtin.browser.navigation_policy import (
    BrowserNavigationPolicy,
    require_http_navigation,
)
from perdura.plugins.builtin.browser.operation_budget import (
    CLOSE_BOUND_MS,
    PLAYWRIGHT_DEFAULT_TIMEOUT_MS,
    DurableTimeout,
    member_ceiling,
    native_timeout,
    requested_timeout_ms,
)
from perdura.plugins.builtin.browser.plugin_ui_route import (
    PLUGIN_UI_ROUTE_PATTERN,
    plugin_ui_route,
)
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
)
from perdura.primitive.identities import ContextId, RunId
from returns.result import Failure

if TYPE_CHECKING:
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Frame,
        Page,
        Playwright,
    )


class BrowserPageNotHeld(RuntimeError):
    """A call named a browser page this session no longer holds.

    Expected: the Agent is told the page is gone and to use a live one.
    """

    def __init__(self, *, browser_id: str, page_id: str) -> None:
        super().__init__(
            "browser page is no longer held: "
            f"browser_id={browser_id!r} page_id={page_id!r}"
        )

    @property
    def agent_sentence(self) -> str:
        return (
            "This browser page is no longer held: it was closed or its session "
            "ended, so nothing ran. Use a page that is still open, and build the "
            "locator from that page."
        )


@runtime_checkable
class LocatorReplay(Protocol):
    """What the driver calls on the module that replays calls on Playwright."""

    def wait_metadata(
        self, member: LocatorMember, arguments: object
    ) -> tuple[dict[str, object], DurableTimeout]: ...

    async def call_member(
        self,
        root: object,
        member: LocatorMember,
        *,
        chain: object,
        arguments: object,
        deadline: LocalDeadline,
        native_limit: DurableTimeout | None = None,
    ) -> dict[str, object]: ...

    async def condition_held_at_start(
        self,
        root: object,
        member: LocatorMember,
        *,
        chain: object,
        arguments: object,
        deadline: LocalDeadline,
    ) -> bool | None: ...

    async def wait_member(
        self,
        root: object,
        member: LocatorMember,
        *,
        chain: object,
        arguments: object,
        held_at_start: bool | None,
        native_limit: DurableTimeout | None = None,
    ) -> dict[str, object]: ...


@runtime_checkable
class PlaywrightLaunch(Protocol):
    async def start_playwright(self) -> Playwright: ...


LOCATOR_REPLAY = PluginImplementationReference(
    plugin=plugin_name("tool-browser"),
    module="perdura.plugins.builtin.browser.locator_replay",
    interface=LocatorReplay,
)
PLAYWRIGHT_LAUNCH = PluginImplementationReference(
    plugin=plugin_name("tool-browser"),
    module="perdura.plugins.builtin.browser.playwright_launch",
    interface=PlaywrightLaunch,
)


# History navigation is resolved from the Host-held Chromium page.
_HISTORY_STEP = {"go_back": -1, "go_forward": 1}


@runtime_checkable
class BrowserSessionIdentity(FDResource, Protocol):
    """Structural contract for resources returned by `BrowserDriver.open`.

    The kernel-op layer above the `open`/`read`/`write`/`close` seam needs
    only the durable `browser_id` identity; behavior tests substitute the
    seam with fixture resources, so the layer must not demand the concrete
    Playwright-backed `BrowserResource`.
    """

    browser_id: str


def _require_network_egress(ctx: StepKernelCtx) -> NetworkEgressPort:
    egress = ctx.network_egress
    if egress is None:
        raise RuntimeError(
            "BrowserDriver: Host network egress is not bound to the Step context; "
            f"run_id={ctx.run_id!r} step_id={ctx.step_id!r}"
        )
    return egress


_PROXY_CLIENT_FAILURES = (
    OSError,
    ValueError,
    EOFError,
    UnicodeDecodeError,
    asyncio.LimitOverrunError,
)

# The client (Playwright) half-closing or resetting its own socket -- a page
# navigating away, a tab closing, an aborted request -- is an ordinary hangup,
# not a proxy fault. Every other _PROXY_CLIENT_FAILURES member (protocol
# violations, unexpected OSErrors) still warrants a warning.
_PROXY_BENIGN_DISCONNECT_TYPES = (ConnectionResetError, BrokenPipeError)


def _is_benign_proxy_disconnect(error: Exception) -> bool:
    if isinstance(error, _PROXY_BENIGN_DISCONNECT_TYPES):
        return True
    return isinstance(error, OSError) and error.errno == errno.ENOTCONN


def _nothing_held() -> frozenset[tuple[str, int]]:
    return frozenset()


def page_endpoint(url: str) -> tuple[str, int] | None:
    """The host and port an HTTP address reaches, None for any other address."""

    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or parts.hostname is None:
        return None
    return parts.hostname, parts.port or (443 if scheme == "https" else 80)


class BrowserNetworkProxy:
    """One Browser-owned loopback proxy and all accepted connection tasks."""

    def __init__(self, egress: NetworkEgressPort, *, browser_id: str) -> None:
        self._held: HeldEndpoints = _nothing_held
        self._given = egress
        self._egress = egress
        self._background = self._resource_route(egress)
        self._actions = 0
        self._browser_id = browser_id
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._denials: list[NetworkEgressDenied] = []

    def refresh_authority(self, egress: NetworkEgressPort) -> None:
        self._given = egress
        if isinstance(egress, HeldEndpointEgressPort):
            egress = egress.holding(self._held)
        self._egress = egress
        self._background = self._resource_route(egress)

    def _resource_route(self, egress: NetworkEgressPort) -> NetworkEgressPort | None:
        """The route the page's own requests take while no action is running.

        The page belongs to this session, not to the Step whose call last
        reached it: while the proxy is open its requests are admitted under the
        Context's current permissions and never ask a person.
        """

        if isinstance(egress, ResourceNetworkEgressPort):
            return egress.resource_background(self._is_open)
        return None

    def _is_open(self) -> bool:
        return self._server is not None

    @contextmanager
    def action(self) -> Iterator[None]:
        """An Agent action is running: its requests use the call's own authority."""

        self._actions += 1
        try:
            yield
        finally:
            self._actions -= 1

    def hold(self, held: HeldEndpoints) -> None:
        """Admit the endpoints the session's pages hold without asking."""

        self._held = held
        self.refresh_authority(self._given)

    def allowed_once(self) -> frozenset[tuple[str, int]]:
        """What a person allowed the current call once, on its own cards."""

        given = self._given
        if isinstance(given, HeldEndpointEgressPort):
            return given.allowed_once()
        return frozenset()

    def _route(self) -> NetworkEgressPort:
        background = self._background
        if self._actions or background is None:
            return self._egress
        return background

    @property
    def url(self) -> str:
        server = self._server
        if server is None or not server.sockets:
            raise RuntimeError(
                "BrowserNetworkProxy.url: proxy is not open; expected=active listener"
            )
        port = int(server.sockets[0].getsockname()[1])
        return f"http://127.0.0.1:{port}"

    async def open(self) -> None:
        if self._server is not None:
            raise RuntimeError(
                "BrowserNetworkProxy.open: proxy is already open; expected=one lease"
            )
        server = await asyncio.start_server(self._accept, host="127.0.0.1", port=0)
        if not isinstance(server, asyncio.Server):
            server.close()
            await server.wait_closed()
            raise TypeError(
                "BrowserNetworkProxy.open: asyncio returned an unsupported server; "
                f"server_type={type(server).__name__}"
            )
        self._server = server

    async def close(self) -> None:
        server = self._server
        if server is None:
            return
        self._server = None
        server.close()
        # `wait_closed` returns only once every accepted connection has ended, and
        # a connection carrying a request the origin never answers ends only when
        # it is cancelled, so the connections are cancelled first.
        connections = tuple(self._connections)
        for connection in connections:
            connection.cancel()
        if connections:
            await asyncio.gather(*connections, return_exceptions=True)
        await server.wait_closed()

    def take_denial(self) -> NetworkEgressDenied | None:
        if not self._denials:
            return None
        denial = self._denials.pop(0)
        self._denials.clear()
        return denial

    async def _accept(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError(
                "BrowserNetworkProxy._accept: accepted connection has no owner task"
            )
        self._connections.add(task)
        connection = StreamingProxyConnection(
            resolve_egress=self._resolve_egress,
            resolve_http_egress=self._resolve_http_egress,
            report_denial=self._record_denial,
            respond_to_denial=False,
        )
        try:
            await connection.carry(reader, writer)
        except asyncio.CancelledError:
            raise
        except _PROXY_CLIENT_FAILURES as error:
            self._log_client_failure(
                "Browser proxy connection failed",
                phase="proxy_stream",
                error=error,
                peer=writer.get_extra_info("peername"),
            )
        finally:
            self._connections.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except _PROXY_CLIENT_FAILURES as error:
                self._log_client_failure(
                    "Browser proxy client close failed",
                    phase="client_close",
                    error=error,
                    peer=writer.get_extra_info("peername"),
                )

    def _log_client_failure(
        self,
        message: str,
        *,
        phase: str,
        error: Exception,
        peer: object,
    ) -> None:
        log = logger.debug if _is_benign_proxy_disconnect(error) else logger.warning
        log(
            message + " "
            "location=driver.py:BrowserNetworkProxy._accept "
            "reason={reason!r} context=browser_id={browser_id!r} "
            "phase={phase} peer={peer!r}",
            reason=error,
            browser_id=self._browser_id,
            phase=phase,
            peer=peer,
        )

    def _resolve_egress(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        if destination.host == PLUGIN_UI_HOST:
            raise NetworkEgressDenied(
                "The reserved Plugin UI host has no network service",
                destination=destination,
            )
        return self._route()

    def _resolve_http_egress(
        self, destination: NetworkDestinationRequirement
    ) -> NetworkEgressPort:
        route = self._resolve_egress(destination)
        if not isinstance(route, HostBrowserEgressProjectionPort):
            raise NetworkEgressDenied(
                "Browser transport requires its actual Host egress projection",
                destination=destination,
            )
        return route.for_host_browser()

    def _record_denial(
        self,
        endpoint: str,
        denied: NetworkEgressDenied,
    ) -> None:
        del endpoint
        self._denials.append(denied)


def _is_network_navigation_failure(error: Exception) -> bool:
    """Whether Chromium failed this action's own request at the network."""

    return "net::ERR_" in str(error)


class _CloseSteps:
    """Which cleanup step of one close was waiting when its bound expired."""

    def __init__(self) -> None:
        self.unanswered: str | None = None

    def step(
        self, name: str, release: Callable[[], Awaitable[None]]
    ) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            try:
                await release()
            except asyncio.CancelledError:
                if self.unanswered is None:
                    self.unanswered = name
                raise

        return run


class BrowserResource(FDResource):
    """Open file entry for a Playwright browser session.

    browser_id is a short hex token generated at open() time. Pages live in
    ``_pages`` keyed by driver-assigned ``page_id``; create() starts with none.
    """

    resource_type: ClassVar[str] = "browser"

    def __init__(
        self,
        playwright: Playwright,
        browser: Browser,
        context: BrowserContext,
        network_proxy: BrowserNetworkProxy,
        processes: LaunchedProcesses,
        browser_id: str,
        context_id: str,
        authorization_run_id: RunId | None,
        on_close: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._playwright = playwright
        self._browser = browser
        self._context = context
        self._pages: dict[str, Page] = {}
        self._page_locks: dict[str, asyncio.Lock] = {}
        # The host each page holds since a call that reached it was admitted.
        self._held: dict[str, tuple[str, int]] = {}
        self._network_proxy = network_proxy
        network_proxy.hold(self.held_endpoints)
        self._processes = processes
        self.browser_id: str = browser_id
        self.context_id: str = context_id
        self.authorization_run_id = authorization_run_id
        self.created_at: float = time.time()
        self.last_activity_at: float = self.created_at
        self._on_close = on_close
        self._op_lock = asyncio.Lock()
        self._closed = False
        self._waits: dict[str, asyncio.Task[dict[str, object]]] = {}
        self._plugin_ui_refusal: PluginUiUnavailable | None = None
        self.navigation_policy = BrowserNavigationPolicy(self.end_page)

    def refresh_authority(
        self, egress: NetworkEgressPort, *, run_id: RunId | None
    ) -> None:
        """Use this call's authority while retaining the Context's resource."""

        self._network_proxy.refresh_authority(egress)
        self.authorization_run_id = run_id

    def hold(self, page_id: str) -> None:
        """The page holds the host a person allowed the call that reached it once.

        It keeps holding it while it stays there; a page on another host, or
        one a rule admitted, holds nothing.
        """

        page = self._pages.get(page_id)
        endpoint = None if page is None else page_endpoint(page.url)
        if endpoint is not None and (
            self._held.get(page_id) == endpoint
            or endpoint in self._network_proxy.allowed_once()
        ):
            self._held[page_id] = endpoint
        else:
            self._held.pop(page_id, None)

    def holds(self, page_id: str, url: str) -> bool:
        """Whether the page still shows the host it holds, and `url` is there.

        Allow once on reaching a host covers that page until it leaves it.
        """

        held = self._held.get(page_id)
        page = self._pages.get(page_id)
        return (
            held is not None
            and page is not None
            and not page.is_closed()
            and page_endpoint(page.url) == held
            and page_endpoint(url) == held
        )

    def held_endpoints(self) -> frozenset[tuple[str, int]]:
        return frozenset(
            endpoint
            for page_id, endpoint in self._held.items()
            if (page := self._pages.get(page_id)) is not None
            and not page.is_closed()
            and page_endpoint(page.url) == endpoint
        )

    def page(self, page_id: str) -> Page:
        live = self._pages.get(page_id)
        if live is None:
            raise BrowserPageNotHeld(browser_id=self.browser_id, page_id=page_id)
        self.navigation_policy.require_served(live)
        return live

    async def end_page(self, page: Page) -> None:
        """Close one page, or end the session when that close does not end.

        Chromium drops a page close sent while the page commits a navigation,
        and Playwright then waits for it without a limit. The context close of
        the session ends such a page.
        """

        try:
            with anyio.fail_after(CLOSE_BOUND_MS / 1000):
                await page.close()
        except Exception as error:
            if page.is_closed():
                return
            logger.warning(
                "Browser page close did not end; closing its session "
                "location=driver.py:BrowserResource.end_page "
                "reason={reason} after at most {bound_ms} ms "
                "context=browser_id={browser_id!r} page_id={page_id!r}",
                reason=type(error).__name__,
                bound_ms=CLOSE_BOUND_MS,
                browser_id=self.browser_id,
                page_id=next(
                    (key for key, held in self._pages.items() if held is page), None
                ),
            )
            await self.close()

    def page_lock(self, page_id: str) -> asyncio.Lock:
        lock = self._page_locks.get(page_id)
        if lock is None:
            lock = asyncio.Lock()
            self._page_locks[page_id] = lock
        return lock

    def register_wait(
        self, wait_id: str, task: asyncio.Task[dict[str, object]]
    ) -> None:
        self._waits[wait_id] = task

    def forget_wait(self, wait_id: str) -> None:
        self._waits.pop(wait_id, None)

    async def cancel_wait(self, wait_id: str) -> None:
        task = self._waits.pop(wait_id, None)
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _cancel_waits(self) -> None:
        waits = tuple(self._waits)
        for wait_id in waits:
            await self.cancel_wait(wait_id)

    async def close(self) -> None:
        async with self._op_lock:
            if self._closed:
                return
            self._closed = True
            on_close = self._on_close
            self._on_close = None
            self._pages.clear()
            self._held.clear()
            await self.navigation_policy.close()
            await self._cancel_waits()
            if on_close is not None:
                await on_close(self.browser_id)
            await self._release_within_bound()

    async def _release_within_bound(self) -> None:
        """Release the session, or end its processes when Playwright stops answering.

        The cancel scope cancels every step still to run once the bound expires,
        not only the one it interrupted.
        """
        steps = _CloseSteps()
        with anyio.move_on_after(CLOSE_BOUND_MS / 1000) as bound:
            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(
                    steps.step("playwright.stop", self._playwright.stop)
                )
                cleanup.push_async_callback(
                    steps.step("browser.close", self._browser.close)
                )
                cleanup.push_async_callback(
                    steps.step("network_proxy.close", self._network_proxy.close)
                )
                # One context close ends every page at once; a page close can be
                # dropped by Chromium while that page commits a navigation.
                cleanup.push_async_callback(
                    steps.step("context.close", self._context.close)
                )
        if not bound.cancelled_caught:
            return
        self._processes.terminate()
        logger.warning(
            "Browser close did not finish within its bound; ended its processes "
            "location=driver.py:BrowserResource.close "
            "reason={unanswered} did not answer within {bound_ms} ms "
            "context=browser_id={browser_id!r}",
            unanswered=steps.unanswered,
            bound_ms=CLOSE_BOUND_MS,
            browser_id=self.browser_id,
        )

    def take_network_denial(self) -> NetworkEgressDenied | None:
        return self._network_proxy.take_denial()

    def action(self) -> AbstractContextManager[None]:
        return self._network_proxy.action()

    @property
    def closed(self) -> bool:
        return self._closed

    def refuse_plugin_ui(self, refusal: PluginUiUnavailable) -> None:
        self._plugin_ui_refusal = refusal

    def take_plugin_ui_refusal(self) -> PluginUiUnavailable | None:
        refusal, self._plugin_ui_refusal = self._plugin_ui_refusal, None
        return refusal


def _require_playwright_resource(
    session: BrowserSessionIdentity, *, context: str
) -> BrowserResource:
    """Narrow a session resource to the Playwright-backed implementation.

    The concrete `read`/`write`/`close` bodies drive a real Playwright page;
    only they demand the nominal type. The seam above them stays structural
    so tests can substitute fixture resources.
    """
    if not isinstance(session, BrowserResource):
        raise TypeError(
            f"{context}: expected BrowserResource, got "
            f"resource_type={getattr(session, 'resource_type', None)!r}"
        )
    return session


class BrowserDriver(ResourceDriver):
    """VFS driver for Playwright browser automation.

    _sessions maps browser_id → BrowserResource for all currently-open
    sessions, and is the only authority for whether an identity may still be
    used.  The mapping serves the connect_id reconnect path: after a cloudpickle
    restore the caller supplies the previously-allocated browser_id and the
    driver returns the live resource.  An identity this driver no longer holds
    is refused rather than rebuilt, so a released browser cannot be resurrected
    behind the Agent's back.
    """

    resource_type = "browser"

    def __init__(
        self,
        config: BrowserConfig | None = None,
        *,
        implementations: PluginImplementationResolver,
        config_resolver: Callable[[StepKernelCtx], Awaitable[BrowserConfig]]
        | None = None,
    ) -> None:
        self._implementations = implementations
        self.config = config or BrowserConfig()
        self._config_resolver = config_resolver
        self._sessions: dict[str, BrowserResource] = {}
        self._ended: dict[str, SessionState] = {}
        self._ended_owner: dict[str, str] = {}
        self._plugin_ui: PluginUiResolver | None = None
        self._completions = HandleCompletionTasks()

    def bind_plugin_ui(self, resolver: PluginUiResolver) -> None:
        """Let a page that navigates to a reserved Plugin UI URL reach its UI.

        Bound once, by the Host composition that owns the Dashboard; a browser
        opened without one refuses the reserved host.
        """
        if self._plugin_ui is not None:
            raise RuntimeError(
                "BrowserDriver.bind_plugin_ui: a Plugin UI resolver is already bound"
            )
        self._plugin_ui = resolver

    def _is_authorized_live_browser_access(
        self, context_id: str, resource: BrowserResource
    ) -> bool:
        return resource.context_id == context_id

    def _is_authorized_browser_identity_access(
        self, context_id: str, browser_id: str
    ) -> bool:
        resource = self._sessions.get(browser_id)
        return resource is not None and self._is_authorized_live_browser_access(
            context_id, resource
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        try:
            await self._completions.release_context(context_id)
        finally:
            with anyio.CancelScope(shield=True):
                async with AsyncExitStack() as cleanup:
                    for resource in tuple(self._sessions.values()):
                        if resource.context_id == str(context_id):
                            logger.info(
                                "[browser] closing session on Context release; "
                                "context_id={} browser_id={}",
                                context_id,
                                resource.browser_id,
                            )
                            cleanup.push_async_callback(resource.close)

    async def shutdown(self) -> None:
        await self._completions.shutdown()

    held_handle_types: ClassVar[frozenset[str]] = frozenset(
        {
            BrowserSession.contract.handle_type,
            PageHandle.contract.handle_type,
            LocatorHandle.contract.handle_type,
            *(cls.contract.handle_type for cls in INPUT_HANDLE_CLASSES),
        }
    )

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
        """Every live browser session held by this Context, across executions.

        Pages are not listed. A session adopts pages no Handle ever named, a
        popup among them, so a page ends with its session or by its own close.
        """

        return tuple(
            HeldResource(
                handle_type=BrowserSession.contract.handle_type,
                identity=(("browser_id", browser_id),),
            )
            for browser_id, resource in sorted(self._sessions.items())
            if resource.context_id == str(context_id)
        )

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        """Close one browser session `held_by` returned for the same Context."""

        browser_id = str(dict(resource.identity)["browser_id"])
        held = self._sessions.get(browser_id)
        if held is None or held.context_id != str(context_id):
            return
        self._end_session(browser_id, SessionState.CLOSED)
        await held.close()

    def holds(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> bool:
        """Whether this driver holds the session, and the page when one is named.

        A closed page stays in the page table until a later call forgets it,
        so a page counts as held only while it is not closed.
        """
        resource = self._sessions.get(str(identity.get("browser_id") or ""))
        if resource is None or resource.context_id != str(context_id):
            return False
        page_id = identity.get("page_id")
        if not isinstance(page_id, str) or not page_id:
            return True
        page = resource._pages.get(page_id)
        return page is not None and not page.is_closed()

    def recorded_end(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> SessionState | None:
        """Why this browser identity is no longer held, or ``None`` if unrecorded."""

        del context_id
        browser_id = identity.get("browser_id")
        if not isinstance(browser_id, str) or not browser_id:
            return None
        return self._ended.get(browser_id)

    def _end_session(self, browser_id: str, why: SessionState) -> None:
        """Record why this browser_id is no longer held. The first record wins."""

        resource = self._sessions.pop(browser_id, None)
        if browser_id not in self._ended:
            self._ended[browser_id] = why
            if resource is not None:
                self._ended_owner[browser_id] = resource.context_id

    def _on_disconnected(self, browser_id: str) -> None:
        self._end_session(browser_id, SessionState.CRASHED)

    @staticmethod
    def _workspace_requirement(ctx: StepKernelCtx) -> PermissionRequirement:
        return PermissionRequirement(
            object=BrowserWorkspacePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ContextId(str(ctx.context_id)),
                profile_identity=BrowserBackend.PLAYWRIGHT_CHROMIUM.value,
            ),
            level=PermissionLevel.READ_WRITE,
        )

    async def _prepare_create(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if arguments:
            raise ValueError("browser.create accepts no arguments")
        intent = BrowserCreate(config=await self._runtime_config(ctx))
        requirement = self._workspace_requirement(ctx)

        async def execute(value: BrowserCreate, current: StepKernelCtx) -> JsonValue:
            resource = await self.open({}, current, prepared_config=value.config)
            if not isinstance(resource, BrowserSessionIdentity):
                raise TypeError("Browser create requires a session identity")
            return {"browser_id": resource.browser_id}

        return PreparedEffect(intent, execute, (requirement,), ownership=(requirement,))

    def _require_held_session(
        self, request: BrowserSessionCall, ctx: StepKernelCtx
    ) -> BrowserResource:
        browser_id = request.browser_id
        live = self._sessions.get(browser_id)
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(
                owner_context_id=live.context_id
                if live is not None
                else self._ended_owner.get(browser_id),
                resource=live,
                serving=live is not None and not live._closed,
            ),
        )
        if isinstance(granted, Failure):
            why = self._ended.get(browser_id)
            if granted.failure().kind is RefusalKind.RESOURCE_CLOSED:
                raise BrowserSessionEnded(
                    browser_id=browser_id, reason=why or SessionState.CLOSED
                )
            raise ValueError("Browser session is not held by the calling Context")
        resource = granted.unwrap().resource
        if not isinstance(resource, BrowserResource):
            raise TypeError("A held browser session is a BrowserResource")
        return resource

    async def _prepare_close(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        intent = BrowserSessionCall.model_validate(arguments)
        resource = self._require_held_session(intent, ctx)
        requirement = self._workspace_requirement(ctx)

        async def execute(
            value: BrowserSessionCall, current: StepKernelCtx
        ) -> JsonValue:
            if self._require_held_session(value, current) is not resource:
                raise ValueError("Prepared browser session is no longer held")
            return validate_json_value(
                await self.browser_close({"browser_id": value.browser_id}, current),
                location="browser.close result",
            )

        return PreparedEffect(intent, execute, (requirement,), ownership=(requirement,))

    def _plugin_requirement(
        self,
        url: str,
        resource: BrowserResource,
        ctx: StepKernelCtx,
        level: PermissionLevel,
    ) -> PermissionRequirement | None:
        named = parse_plugin_ui_url(url)
        if named is None:
            return None
        plugin, _ = named
        return PermissionRequirement(
            object=PluginBindingPermissionObject(
                instance_id=ctx.instance_id,
                context_id=ContextId(resource.context_id),
                package_name=str(plugin),
            ),
            level=level,
        )

    def _url_requirement(
        self,
        url: str,
        resource: BrowserResource,
        ctx: StepKernelCtx,
        level: PermissionLevel,
    ) -> PermissionRequirement | None:
        """Requirement for an explicit navigation target the Host selected."""

        if url == "about:blank":
            return None
        plugin = self._plugin_requirement(url, resource, ctx, level)
        if plugin is not None:
            return plugin
        require_http_navigation(url)
        parts = urlsplit(url)
        if parts.hostname is None:
            raise ValueError("Browser destination requires an actual endpoint")
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        # The Agent names this destination, so it is refused like any other
        # Task-facing one before an endpoint object can be offered.
        refuse_unaddressable_destination(
            NetworkDestinationRequirement(host=parts.hostname, port=port)
        )
        return PermissionRequirement(
            object=NetworkEndpointPermissionObject(
                instance_id=ctx.instance_id,
                namespace=NetworkNamespace.HOST,
                host=parts.hostname,
                port=port,
            ),
            level=level,
        )

    def _passive_frame_requirement(
        self,
        page: Page,
        frame: Frame,
        resource: BrowserResource,
        ctx: StepKernelCtx,
        level: PermissionLevel,
    ) -> PermissionRequirement | None:
        """Observe one current Host-held frame without treating it as navigation.

        Explicit ``goto`` and history still go through ``_url_requirement``.
        A data or blob frame names no network endpoint, and its embedded host
        is not granted. A frame attached before its first document commits has
        no URL and holds nothing to act on; its document is admitted when it
        loads and observed by the next call. Other non-HTTP documents stay
        refused.
        """

        url = frame.url
        if url in {"", "about:blank", "chrome-error://chromewebdata/"}:
            return None
        plugin = self._plugin_requirement(url, resource, ctx, level)
        if plugin is not None:
            return plugin
        if frame is not page.main_frame and urlsplit(url).hostname == PLUGIN_UI_HOST:
            return self._plugin_requirement(page.url, resource, ctx, level)
        scheme = urlsplit(url).scheme.lower()
        if scheme in {"data", "blob"}:
            return None
        if (
            url == "about:srcdoc"
            and frame is not page.main_frame
            and urlsplit(page.main_frame.url).scheme.lower() in {"http", "https"}
        ):
            return None
        return self._url_requirement(url, resource, ctx, level)

    @staticmethod
    def _source_urls(page: Page) -> tuple[str, ...]:
        # Frames can carry a distinct authority. Include every held frame rather
        # than treating a same-page locator as evidence of a same-origin target.
        return tuple(dict.fromkeys((page.url, *(frame.url for frame in page.frames))))

    @staticmethod
    def _member_preparation(
        member: LocatorMember,
    ) -> Callable[
        [BrowserDriver, JsonObject, StepKernelCtx], Awaitable[PreparedEffectPort]
    ]:
        async def prepare(
            driver: BrowserDriver, arguments: JsonObject, ctx: StepKernelCtx
        ) -> PreparedEffectPort:
            if member.module == BROWSER_TOOL_MODULE:
                # The emitter includes `arguments` on every member call. This
                # session call has none, so the object must be empty. The
                # retained intent is still only the session identity.
                wire = BrowserSessionMethodWire.model_validate(arguments)
                intent = BrowserSessionCall(browser_id=wire.browser_id)
                resource = driver._require_held_session(intent, ctx)
                requirement = driver._workspace_requirement(ctx)

                async def execute_session(
                    value: BrowserSessionCall, current: StepKernelCtx
                ) -> JsonValue:
                    if driver._require_held_session(value, current) is not resource:
                        raise ValueError("Prepared browser session is no longer held")
                    return validate_json_value(
                        await driver.browser_new_page(
                            {"browser_id": value.browser_id}, current
                        ),
                        location="browser.new_page result",
                    )

                return PreparedEffect(
                    intent, execute_session, (requirement,), ownership=(requirement,)
                )
            request = BrowserCallWire.model_validate(arguments)
            resource = driver._require_held_session(
                BrowserSessionCall(browser_id=request.browser_id), ctx
            )
            page = resource.page(request.page_id)
            if page.is_closed():
                raise ValueError("Browser page is closed")
            wire = parse_wire_arguments(request.arguments)
            if (
                ctx.run_id is None
                and member.playwright_timeout
                and member.adapter is not ResultAdapter.ASYNC_HANDLE
            ):
                requested_timeout_ms(wire.pop("timeout", None), call=member.operation)
            bind_member_arguments(member, (), dict(wire))
            if request.chain is not None:
                parse_chain(request.chain)
            sources = driver._source_urls(page)
            intent = BrowserCall.freeze(request, sources)
            level = (
                PermissionLevel.READ
                if member.kind in {LocatorMemberKind.READ, LocatorMemberKind.SCREENSHOT}
                and member.adapter is not ResultAdapter.ASYNC_HANDLE
                and not member.waits
                else PermissionLevel.READ_WRITE
            )
            workspace = driver._workspace_requirement(ctx)
            # What the page holds was admitted with the call that reached it.
            requirements = [
                requirement
                for frame in page.frames
                if not resource.holds(request.page_id, frame.url)
                and (
                    requirement := driver._passive_frame_requirement(
                        page, frame, resource, ctx, level
                    )
                )
                is not None
            ]
            # A newly created blank page has no network endpoint, but remains an
            # operation on the exact Context-owned browser workspace.
            if not requirements:
                requirements.append(workspace.model_copy(update={"level": level}))
            display: PageAction | None = None
            if member.name == "goto":
                destination = wire.get("url")
                if not isinstance(destination, str):
                    raise ValueError("Browser navigation requires a URL")
                require_http_navigation(destination)
                target = (
                    None
                    if resource.holds(request.page_id, destination)
                    else driver._url_requirement(
                        destination, resource, ctx, PermissionLevel.READ_WRITE
                    )
                )
                if target is not None:
                    requirements.append(target)
                    endpoint = page_endpoint(destination)
                    if endpoint is not None:
                        # Allow once covers the page until it leaves the host.
                        display = PageAction(url=destination, host=endpoint[0])
            step = _HISTORY_STEP.get(member.name)
            history_target: str | None = None
            if step is not None:
                # CDP history is an observation of the held page, authorized
                # before preparation reads it.
                await ctx.require_permissions(
                    tuple(requirements), ownership=(workspace,)
                )
                entries, index = await driver._navigation_history(page)
                destination_index = index + step
                if 0 <= destination_index < len(entries):
                    history_target = entries[destination_index]
                    target = (
                        None
                        if resource.holds(request.page_id, history_target)
                        else driver._url_requirement(
                            history_target, resource, ctx, PermissionLevel.READ_WRITE
                        )
                    )
                    if target is not None:
                        requirements.append(target)
            complete = tuple(dict.fromkeys(requirements))

            async def execute_page(
                value: BrowserCall, current: StepKernelCtx
            ) -> JsonValue:
                async def recheck() -> None:
                    held = driver._require_held_session(
                        BrowserSessionCall(browser_id=value.browser_id), current
                    )
                    if (
                        held is not resource
                        or held.page(value.page_id) is not page
                        or page.is_closed()
                    ):
                        raise ValueError("Prepared browser page is no longer held")
                    await current.require_permissions(complete, ownership=(workspace,))
                    if driver._source_urls(page) != value.source_urls:
                        raise ValueError("Prepared browser page destination changed")
                    if step is not None:
                        entries_now, index_now = await driver._navigation_history(page)
                        next_index = index_now + step
                        destination_now = (
                            entries_now[next_index]
                            if 0 <= next_index < len(entries_now)
                            else None
                        )
                        if destination_now != history_target:
                            raise ValueError(
                                "Prepared browser history destination changed"
                            )

                await recheck()
                result = validate_json_value(
                    await driver._call_member(
                        member,
                        dict(value.arguments()),
                        current,
                        held=(resource, page, value.page_id),
                        before_effect=recheck,
                    ),
                    location="browser member result",
                )
                resource.hold(value.page_id)
                return result

            return PreparedEffect(
                intent,
                execute_page,
                complete,
                ownership=(workspace,),
                target_evidence=tuple(
                    PermissionTargetEvidence(
                        object=requirement.object,
                        reason="Host-held browser destination",
                    )
                    for requirement in complete
                ),
                display=display,
            )

        return prepare

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        # (kernel op name, provider, Tool module, Tool contract leaf name). The
        # authority a mutation requires names the Handle method the Agent
        # calls, not the kernel operation. The members of the
        # generated surface are registered below, one operation each.
        providers = (
            ("browser.create", cls.browser_create, BROWSER_TOOL_MODULE, "create"),
            ("browser.close", cls.browser_close, BROWSER_TOOL_MODULE, "close"),
        )
        session_members = {member.name: member for member in SESSION_MEMBERS}
        generated = (
            *(
                (member, cls._member_provider(member))
                for member in (
                    *LOCATOR_MEMBERS,
                    *PAGE_MEMBERS,
                    *KEYBOARD_MEMBERS,
                    *MOUSE_MEMBERS,
                    *TOUCHSCREEN_MEMBERS,
                )
                if member.crosses_the_kernel
            ),
            # The session's `close` ends the whole process, so `browser.close`
            # above serves it; `new_page` is the one session call left.
            (session_members["new_page"], cls.browser_new_page),
        )
        # The browser is the one surface that bounds itself: cancelling the
        # Python awaitable does not stop a Playwright wait, so the guard hands
        # each call its budget and Playwright's own error is the one that wins.
        return (
            *(
                kernel_op(
                    name,
                    provider,
                    prepare=KernelPreparationBinding(
                        cls._prepare_create
                        if name == "browser.create"
                        else cls._prepare_close,
                        owner_type=cls,
                    ),
                    module=module,
                    # Starting a browser process is as long as a page load.
                    ceiling=(
                        SyscallCeiling.EXTERNAL
                        if name == "browser.create"
                        else SyscallCeiling.INLINE
                    ),
                    enforcement=SyscallEnforcement.PROVIDER,
                )
                for name, provider, module, tool_name in providers
            ),
            *(
                kernel_op(
                    member.operation,
                    provider,
                    prepare=KernelPreparationBinding(
                        cls._member_preparation(member), owner_type=cls
                    ),
                    module=member.module,
                    ceiling=member_ceiling(member),
                    enforcement=SyscallEnforcement.PROVIDER,
                )
                for member, provider in generated
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    @staticmethod
    def _member_provider(
        member: LocatorMember,
    ) -> Callable[[BrowserDriver, dict[str, object], StepKernelCtx], Awaitable[object]]:
        async def provide(
            driver: BrowserDriver, args: dict[str, object], ctx: StepKernelCtx
        ) -> object:
            return await driver._call_member(member, args, ctx)

        return provide

    async def _navigation_history(self, page: Page) -> tuple[Sequence[str], int]:
        """The page's session history and its current entry, as Chromium holds it.

        Playwright exposes no history, so the Host asks the page's own CDP
        session; the one backend is Chromium.
        """

        session = await page.context.new_cdp_session(page)
        try:
            with anyio.fail_after(CLOSE_BOUND_MS / 1000):
                history = await session.send("Page.getNavigationHistory")
        finally:
            with anyio.CancelScope(shield=True):
                await session.detach()
        entries = tuple(str(entry.get("url") or "") for entry in history["entries"])
        return entries, int(history["currentIndex"])

    async def _call_member(
        self,
        member: LocatorMember,
        args: dict[str, object],
        ctx: StepKernelCtx,
        *,
        held: tuple[BrowserResource, Page, str] | None = None,
        before_effect: Callable[[], Awaitable[None]] | None = None,
    ) -> object:
        filled = filled_arguments()
        if filled is not None:
            args = {**args, "arguments": filled["arguments"]}
        credentials = boundary_credentials()
        try:
            answer = await self._call_member_effect(
                member,
                args,
                ctx,
                credentials,
                held=held,
                before_effect=before_effect,
            )
            return answer
        except Exception as error:
            if not credentials:
                raise
            raise SecretMaskedError(error, secret_mask(credentials)) from None

    async def _call_member_effect(
        self,
        member: LocatorMember,
        args: dict[str, object],
        ctx: StepKernelCtx,
        credentials: tuple[str, ...],
        *,
        held: tuple[BrowserResource, Page, str] | None = None,
        before_effect: Callable[[], Awaitable[None]] | None = None,
    ) -> object:
        """Replay the Agent's chain on its page and make one member's call.

        One operation serves a call on a page, on a locator of a page and on a
        nested locator: the identity in `args` says which page the chain starts
        from, and no chain means the page itself. Every answer also carries the
        values the page's synchronous attributes read now.
        """
        resource, page, lock_id = (
            held if held is not None else await self._resolve_page(ctx, args)
        )
        if held is not None:
            # A prepared call keeps its checked page. The proxy admits the hop
            # through this operation's egress; an earlier operation's origin is
            # no longer a live source.
            resource.refresh_authority(
                _require_network_egress(ctx),
                run_id=ctx.run_id,
            )
        resource.navigation_policy.check(page)
        root = page
        chain = args.get("chain")
        arguments = args.get("arguments") or {}
        if member.name == "goto" and isinstance(arguments, dict):
            require_http_navigation(str(arguments.get("url") or ""))

        if member.adapter is ResultAdapter.ASYNC_HANDLE:

            async def start() -> object:
                with resource.navigation_policy.serving(page):
                    if before_effect is not None:
                        await before_effect()
                    return await self._start_browser_wait(
                        member,
                        args,
                        ctx,
                        resource=resource,
                        page=page,
                        root=root,
                        arguments=arguments,
                    )

            async with resource.page_lock(lock_id):
                if member.permission is PermissionClass.GATED:
                    return await self._run_browser_write(
                        ctx, resource, member.operation, args, start
                    )
                return await start()

        async def execute() -> object:
            native_limit = (
                native_timeout(
                    arguments.get("timeout") if isinstance(arguments, dict) else None,
                    call=member.operation,
                    setting=ctx.settings.operation_timeout,
                )
                if ctx.run_id is None
                else None
            )

            async def dispatch() -> object:
                if before_effect is not None:
                    await before_effect()
                return await self._implementations.resolve(LOCATOR_REPLAY).call_member(
                    root,
                    member,
                    chain=chain,
                    arguments=arguments,
                    deadline=ctx.deadline,
                    native_limit=native_limit,
                )

            navigated = asyncio.Event()

            def on_navigation(_frame: object) -> None:
                navigated.set()

            if member.input_device is None:
                navigation_budget = SyscallBudget.of(
                    ctx.deadline,
                    member_ceiling(member),
                    stated=None
                    if native_limit is None
                    else native_limit.operation_seconds,
                )
                dispatched_at = time.monotonic()
                page.on("framenavigated", on_navigation)
                try:
                    try:
                        answer = await dispatch()
                    except Exception as error:
                        if "Execution context was destroyed" in str(error):
                            remaining = max(
                                navigation_budget.allowed_seconds
                                - (time.monotonic() - dispatched_at),
                                0,
                            )
                            with anyio.move_on_after(remaining):
                                await navigated.wait()
                        resource.navigation_policy.check(page)
                        if (
                            native_limit is not None
                            and isinstance(error, TimeoutError)
                            and member.effect is ToolEffect.MUTATE
                        ):
                            with anyio.CancelScope(shield=True):
                                await resource.end_page(page)
                            raise OperationOutcomeUnknown(
                                expected_syscall_error(
                                    call_outcome_sentence(
                                        member.operation,
                                        CallOutcome.OUTCOME_UNKNOWN,
                                        "it did not finish and its owning page was closed",
                                    ),
                                    category=SyscallErrorCategory.TIMEOUT,
                                    summary=f"{member.operation} outcome is unknown; owning page closed",
                                    code=SyscallErrorCode(
                                        "browser_call_outcome_unknown"
                                    ),
                                    details={
                                        "operation": member.operation,
                                        "page_closed": True,
                                    },
                                )
                            ) from error
                        raise
                finally:
                    page.remove_listener("framenavigated", on_navigation)
                resource.navigation_policy.check(page)
            else:
                budget = SyscallBudget.of(
                    ctx.deadline,
                    member_ceiling(member),
                    stated=None
                    if native_limit is None
                    else native_limit.operation_seconds,
                )
                try:
                    with anyio.fail_after(budget.allowed_seconds):
                        answer = await dispatch()
                except BaseException as error:
                    # Remote input can continue after its Python await is cancelled.
                    if not resource.navigation_policy.withdrawn(page):
                        with anyio.CancelScope(shield=True):
                            await resource.end_page(page)
                    if isinstance(error, Exception):
                        resource.navigation_policy.check(page)
                    if isinstance(error, TimeoutError):
                        raise OperationOutcomeUnknown(
                            expected_syscall_error(
                                call_outcome_sentence(
                                    call_label(member.operation, arguments)
                                    or member.operation,
                                    CallOutcome.OUTCOME_UNKNOWN,
                                    "it did not finish and its owning page was closed",
                                ),
                                category=SyscallErrorCategory.TIMEOUT,
                                summary=f"{member.operation} input outcome is unknown; owning page closed",
                                code=SyscallErrorCode("browser_input_outcome_unknown"),
                                details={
                                    "operation": member.operation,
                                    "browser_id": resource.browser_id,
                                    "page_id": lock_id,
                                    "page_closed": True,
                                },
                            )
                        ) from error
                    raise
                resource.navigation_policy.check(page)
            resource.last_activity_at = time.time()
            return answer

        async def serve() -> object:
            with resource.navigation_policy.serving(page):
                return await execute()

        async with resource.page_lock(lock_id):
            if member.permission is PermissionClass.GATED:
                answer = await self._run_browser_write(
                    ctx, resource, member.operation, args, serve
                )
            else:
                answer = await serve()
            if not isinstance(answer, dict):
                return answer
            report = self._report(resource, page)
            if credentials:
                mask = secret_mask(credentials)
                if "value" in answer:
                    external_value = answer.get("value")
                    answer = {
                        **answer,
                        "value": mask.json(
                            validate_json_value(
                                external_value, location="browser fill value"
                            )
                        ),
                    }
                page_report = report.get("page")
                if isinstance(page_report, dict):
                    page_url = page_report.get("url")
                    if isinstance(page_url, str):
                        report = {
                            **report,
                            "page": {**page_report, "url": mask.text(page_url)},
                        }
            return {**answer, **report}

    async def _start_browser_wait(
        self,
        member: LocatorMember,
        args: dict[str, object],
        ctx: StepKernelCtx,
        *,
        resource: BrowserResource,
        page: Page,
        root: object,
        arguments: object,
    ) -> dict[str, object]:
        replay = self._implementations.resolve(LOCATOR_REPLAY)
        native_limit = (
            native_timeout(
                arguments.get("timeout") if isinstance(arguments, dict) else None,
                call=member.operation,
                setting=ctx.settings.operation_timeout,
            )
            if ctx.run_id is None
            else None
        )
        if native_limit is not None and isinstance(arguments, dict):
            arguments = {**arguments, "timeout": native_limit.playwright_ms}
        summary, timeout = replay.wait_metadata(member, arguments)
        if native_limit is not None:
            timeout = native_limit
        wait_kind_raw = summary["wait_kind"]
        try:
            wait_kind = BrowserWaitKind(str(wait_kind_raw))
        except ValueError as error:
            raise ValueError(
                f"unsupported browser wait kind: {wait_kind_raw!r}"
            ) from error
        wait_id = uuid.uuid4().hex[:12]
        operation_id = OperationId(f"handle:browser:{ctx.context_id}:{wait_id}")
        browser_id = str(args.get("browser_id") or "")
        page_id = str(args.get("page_id") or "")
        identity = BrowserWaitIdentity(
            wait_id=wait_id,
            browser_id=browser_id,
            page_id=page_id,
            wait_kind=wait_kind,
            event=str(summary.get("event") or ""),
            state=str(summary.get("state") or ""),
        )
        held_at_start = await replay.condition_held_at_start(
            root,
            member,
            chain=args.get("chain"),
            arguments=arguments,
            deadline=ctx.deadline,
        )

        async def wait() -> dict[str, object]:
            with resource.navigation_policy.serving(page):
                return await replay.wait_member(
                    root,
                    member,
                    chain=args.get("chain"),
                    arguments=arguments,
                    held_at_start=held_at_start,
                    native_limit=native_limit,
                )

        task = asyncio.create_task(wait(), name=f"browser-wait-{wait_id}")
        resource.register_wait(wait_id, task)
        task.add_done_callback(lambda _future: resource.forget_wait(wait_id))
        operations = require_run_owned_operations(ctx)
        try:
            await operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=identity,
                    operation=member.operation,
                    timeout_seconds=timeout.operation_seconds,
                )
            )
        except BaseException:
            await resource.cancel_wait(wait_id)
            raise
        self._completions.register_context_work(
            operation_id,
            run_id=ctx.run_id,
            context_id=ContextId(str(ctx.context_id)),
            close=lambda: resource.cancel_wait(wait_id),
        )
        task.add_done_callback(
            lambda future: self._schedule_browser_wait_completion(
                future,
                run_id=ctx.run_id,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                operation=member.operation,
                context_id=ContextId(str(ctx.context_id)),
                timeout_seconds=timeout.operation_seconds,
            )
        )
        return {
            "value": {
                "operation_id": str(operation_id),
                "wait_id": wait_id,
                "browser_id": browser_id,
                "page_id": page_id,
                "wait_kind": summary["wait_kind"],
                "event": summary.get("event", ""),
                "wait_state": summary.get("state", ""),
            }
        }

    def _schedule_browser_wait_completion(
        self,
        future: asyncio.Future[dict[str, object]],
        *,
        run_id: RunId | None,
        operations,
        operation_id: OperationId,
        identity: BrowserWaitIdentity,
        operation: str,
        context_id: ContextId,
        timeout_seconds: float | None,
    ) -> None:
        self._completions.schedule(
            operation_id,
            lambda: self._complete_browser_wait(
                future,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                operation=operation,
                timeout_seconds=timeout_seconds,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations,
                identity=identity,
                operation=operation,
            ),
        )

    @staticmethod
    async def _complete_browser_wait(
        future: asyncio.Future[dict[str, object]],
        *,
        operations,
        operation_id: OperationId,
        identity: BrowserWaitIdentity,
        operation: str,
        timeout_seconds: float | None,
    ) -> None:
        try:
            result = await await_operation_outcome(future)
        except HandleOperationCancelled:
            await operations.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation=operation,
                    status=OperationOutcome.CANCELLED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("browser_wait_cancelled"),
                        developer=DeveloperDiagnostic(
                            summary=f"Browser wait {identity.wait_id!r} was cancelled"
                        ),
                        agent_sentence=stated_text_sentence(
                            None,
                            "The browser wait was cancelled",
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This call",
                        ),
                        details={},
                    ),
                )
            )
        except Exception as error:
            timed_out = type(error).__name__ == "TimeoutError"
            status = (
                OperationOutcome.TIMED_OUT if timed_out else OperationOutcome.FAILED
            )
            code = "browser_wait_timed_out" if timed_out else "browser_wait_failed"
            await operations.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation=operation,
                    status=status,
                    error=SyscallError(
                        category=(
                            SyscallErrorCategory.TIMEOUT
                            if timed_out
                            else SyscallErrorCategory.EXTERNAL
                        ),
                        code=SyscallErrorCode(code),
                        developer=DeveloperDiagnostic(
                            summary=(
                                f"Browser wait {identity.wait_id!r} timed out"
                                + (
                                    ""
                                    if timeout_seconds is None
                                    else f" after {timeout_seconds:g} seconds"
                                )
                                + f": {type(error).__name__}: {error}"
                                if timed_out
                                else f"Browser wait {identity.wait_id!r} failed: "
                                f"{type(error).__name__}: {error}"
                            )
                        ),
                        agent_sentence=stated_text_sentence(
                            None,
                            "The browser wait timed out"
                            + (
                                ""
                                if timeout_seconds is None
                                else f" after {timeout_seconds:g} seconds"
                            )
                            + f": {type(error).__name__}: {error}"
                            if timed_out
                            else f"The browser wait failed: "
                            f"{type(error).__name__}: {error}",
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This call",
                        ),
                        details=(
                            {"timeout_seconds": timeout_seconds} if timed_out else {}
                        ),
                    ),
                )
            )
        else:
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation=operation,
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=result),
                )
            )

    async def browser_create(
        self,
        args: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        resource = await self.open(args, ctx)
        if not isinstance(resource, BrowserSessionIdentity):
            raise TypeError(
                "BrowserDriver.browser_create: expected browser session resource "
                f"resource_type={getattr(resource, 'resource_type', None)!r}"
            )
        return {"browser_id": resource.browser_id}

    @icontract.require(lambda args: isinstance(args, dict))
    async def open(
        self,
        args: dict[str, object],
        ctx: StepKernelCtx,
        *,
        prepared_config: BrowserConfig | None = None,
    ) -> FDResource:
        current_run_id = str(ctx.run_id or "")
        if "connect_id" in args:
            browser_id: str = str(args["connect_id"])
            current_context_id = str(ctx.context_id or "")
            existing = self._sessions.get(browser_id)
            if existing is None:
                raise RuntimeError(
                    "[BrowserDriver] browser session is no longer held: "
                    f"browser_id={browser_id!r}, "
                    f"current_run_id={current_run_id!r}; the external session "
                    "was released, so this identity cannot be used again — "
                    "create a new browser Handle"
                )
            if not self._is_authorized_live_browser_access(
                current_context_id, existing
            ):
                raise RuntimeError(
                    "[BrowserDriver] live session access denied: "
                    f"browser_id={browser_id!r}, "
                    f"owner_context_id={existing.context_id!r}, "
                    f"current_run_id={current_run_id!r}"
                )
            existing.refresh_authority(_require_network_egress(ctx), run_id=ctx.run_id)
            logger.debug(
                f"[browser] reconnected run_id={current_run_id!r} browser_id={browser_id!r}"
            )
            return existing

        runtime_config = (
            prepared_config
            if prepared_config is not None
            else await self._runtime_config(ctx)
        )
        new_id: str = uuid.uuid4().hex[:8]
        pw, browser, context, network_proxy, processes = await self._open_context(
            runtime_config,
            ctx,
            browser_id=new_id,
        )
        resource = self._new_resource(
            pw,
            browser,
            context,
            network_proxy,
            processes,
            new_id,
            str(ctx.context_id or ""),
            ctx.run_id,
        )
        await resource.navigation_policy.install(context)
        await context.route(
            PLUGIN_UI_ROUTE_PATTERN,
            plugin_ui_route(resource, lambda: self._plugin_ui),
        )
        self._sessions[new_id] = resource
        logger.debug(f"[browser] opened run_id={ctx.run_id!r} browser_id={new_id!r}")
        return resource

    async def _resolve_identity_resource(
        self,
        ctx: StepKernelCtx,
        *,
        browser_id: str,
    ) -> BrowserSessionIdentity:
        if not browser_id:
            raise ValueError("browser operation: browser_id is required")
        resource = await self.open({"connect_id": browser_id}, ctx)
        if not isinstance(resource, BrowserSessionIdentity):
            raise TypeError(
                "BrowserDriver._resolve_identity_resource: expected browser session "
                f"resource, got resource_type={getattr(resource, 'resource_type', None)!r}"
            )
        return resource

    def _adopt_page(self, resource: BrowserResource, page: Page) -> str:
        for page_id, existing in resource._pages.items():
            if existing is page:
                return page_id
        page_id = uuid.uuid4().hex[:8]
        resource._pages[page_id] = page
        return page_id

    async def _resolve_page(
        self,
        ctx: StepKernelCtx,
        args: dict[str, object],
    ) -> tuple[BrowserResource, Page, str]:
        resource = _require_playwright_resource(
            await self._resolve_identity_resource(
                ctx, browser_id=str(args.get("browser_id") or "")
            ),
            context="BrowserDriver._resolve_page",
        )
        page_id = str(args.get("page_id") or "")
        if not page_id:
            raise ValueError("browser page operation: page_id is required")
        return resource, resource.page(page_id), page_id

    async def browser_new_page(
        self,
        args: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        resource = _require_playwright_resource(
            await self._resolve_identity_resource(
                ctx, browser_id=str(args.get("browser_id") or "")
            ),
            context="BrowserDriver.browser_new_page",
        )
        async with resource._op_lock:
            page = await asyncio.wait_for(resource._context.new_page(), timeout=20)
            page_id = self._adopt_page(resource, page)
            resource.last_activity_at = time.time()
        return {"value": page_id, **self._report(resource, page)}

    def _sync_pages(self, resource: BrowserResource) -> list[str]:
        """The live pages of a session, adopting popups and forgetting closed pages."""
        for live in tuple(resource._context.pages):
            self._adopt_page(resource, live)
        for page_id, page in tuple(resource._pages.items()):
            if not page.is_closed():
                continue
            resource._pages.pop(page_id)
            resource._held.pop(page_id, None)
        return list(resource._pages)

    def _report(self, resource: BrowserResource, page: Page) -> dict[str, object]:
        """What a page's synchronous attributes and its session's `pages` read now."""
        return {
            "page": {
                "url": page.url,
                "viewport_size": (
                    dict(page.viewport_size) if page.viewport_size is not None else None
                ),
                "is_closed": page.is_closed(),
            },
            "pages": self._sync_pages(resource),
        }

    async def browser_close(
        self,
        args: dict[str, object],
        ctx: StepKernelCtx,
    ) -> object:
        browser_id = str(args.get("browser_id") or "")
        if not browser_id:
            raise ValueError("browser.close: browser_id is required")
        if not self._is_authorized_browser_identity_access(
            str(ctx.context_id), browser_id
        ):
            raise RuntimeError(
                "[BrowserDriver] live session access denied: "
                f"browser_id={browser_id!r}, context_id={ctx.context_id!r}"
            )
        resource = self._sessions.get(browser_id)
        self._end_session(browser_id, SessionState.CLOSED)
        if resource is not None:
            await resource.close()
        return {"ok": True, "closed": True, "browser_id": browser_id}

    async def _runtime_config(self, ctx: StepKernelCtx) -> BrowserConfig:
        config_resolver = self._config_resolver
        if config_resolver is None:
            return self.config
        return await config_resolver(ctx)

    async def _open_context(
        self,
        config: BrowserConfig,
        ctx: StepKernelCtx,
        *,
        browser_id: str,
    ) -> tuple[
        Playwright, Browser, BrowserContext, BrowserNetworkProxy, LaunchedProcesses
    ]:
        return await self._open_context_with_egress(
            config,
            _require_network_egress(ctx),
            browser_id=browser_id,
        )

    async def _open_context_with_egress(
        self,
        config: BrowserConfig,
        egress: NetworkEgressPort,
        *,
        browser_id: str,
    ) -> tuple[
        Playwright, Browser, BrowserContext, BrowserNetworkProxy, LaunchedProcesses
    ]:
        if config.backend != BrowserBackend.PLAYWRIGHT_CHROMIUM:
            raise ValueError(f"Unsupported browser backend: backend={config.backend!r}")
        async with AsyncExitStack() as acquisition:
            pw = await self._implementations.resolve(
                PLAYWRIGHT_LAUNCH
            ).start_playwright()
            acquisition.push_async_callback(pw.stop)
            network_proxy = BrowserNetworkProxy(egress, browser_id=browser_id)
            await network_proxy.open()
            acquisition.push_async_callback(network_proxy.close)
            browser = await asyncio.wait_for(
                pw.chromium.launch(
                    headless=config.headless,
                    args=(
                        "--disable-quic",
                        "--proxy-bypass-list=<-loopback>",
                        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    ),
                    proxy={"server": network_proxy.url, "bypass": ""},
                    timeout=30_000,
                ),
                timeout=35,
            )
            acquisition.push_async_callback(browser.close)
            processes = await asyncio.wait_for(
                LaunchedProcesses.of(browser),
                timeout=PLAYWRIGHT_DEFAULT_TIMEOUT_MS / 1000,
            )
            context = await browser.new_context(
                has_touch=config.has_touch, service_workers="block"
            )
            acquisition.pop_all()
        return pw, browser, context, network_proxy, processes

    def _new_resource(
        self,
        playwright: Playwright,
        browser: Browser,
        context: BrowserContext,
        network_proxy: BrowserNetworkProxy,
        processes: LaunchedProcesses,
        browser_id: str,
        context_id: str,
        authorization_run_id: RunId | None,
    ) -> BrowserResource:
        browser.on("disconnected", lambda *_args: self._on_disconnected(browser_id))
        return BrowserResource(
            playwright,
            browser,
            context,
            network_proxy,
            processes,
            browser_id,
            context_id,
            authorization_run_id,
            on_close=self._remove_session,
        )

    async def _remove_session(self, browser_id: str) -> None:
        self._end_session(browser_id, SessionState.CLOSED)

    async def close(self, session: BrowserSessionIdentity, ctx: StepKernelCtx) -> None:
        del ctx
        resource = _require_playwright_resource(session, context="BrowserDriver.close")
        self._end_session(resource.browser_id, SessionState.CLOSED)
        await resource.close()
        return None

    async def _run_browser_write(
        self,
        _ctx: StepKernelCtx,
        _resource: BrowserResource,
        _op: str,
        _args: dict[str, object],
        execute: Callable[[], Awaitable[object]],
    ) -> object:
        _resource.take_plugin_ui_refusal()
        # Background requests the page sent before this action, such as ones
        # refused after a permission was revoked, are not this action's.
        _resource.take_network_denial()
        try:
            with _resource.action():
                return await execute()
        except Exception as error:
            denial = _resource.take_network_denial()
            if denial is not None:
                if _is_network_navigation_failure(error):
                    raise denial from error
                # The action failed for its own reason; the refusal happened
                # while it ran and is named beside that reason.
                error.add_note(
                    "A request the page sent while this action ran was refused "
                    f"by the network permission: {denial}"
                )
            refusal = _resource.take_plugin_ui_refusal()
            if refusal is not None:
                raise refusal from error
            raise
