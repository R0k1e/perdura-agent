"""Agent-facing browser session and page handles.

A session and a page are Playwright's `BrowserContext` and `Page`: their members,
parameters and defaults are generated from Playwright (`locator_surface`)
and this module only declares the two handles and the state they read locally.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.handle import SessionHandle
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    SessionProtocol,
    ToolEffect,
    ToolGist,
    ToolTier,
)
from perdura.plugins.builtin.browser.browser_results import (
    OperationReport,
    PageState,
)
from perdura.plugins.builtin.browser.input_devices import (
    attribute_contracts,
    input_attributes,
)
from perdura.plugins.builtin.browser.locator_handle import (
    ChainCarrier,
    ChainScope,
    RefusedMembers,
    attributes_sentence,
    call_members,
    chain_members,
    member_contract,
    method_contracts,
    refusals_of,
)
from perdura.plugins.builtin.browser.locator_members import (
    PAGE_TOOL_MODULE,
    LocatorMember,
)
from perdura.plugins.builtin.browser.locator_surface import (
    PAGE_MEMBERS,
    SCOPE_MEMBERS,
    SESSION_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    timeout_sentence,
)
from pydantic import Field, PrivateAttr

# The spellings this surface had before it was Playwright's, and what replaced each.
_REPLACED_ON_PAGE = {
    "navigate": "use goto(url)",
    "get_url": "read the url attribute",
    "snapshot": "use aria_snapshot(mode='ai')",
    "network_requests": "use requests()",
}
_REPLACED_ON_SESSION = {
    "open_tab": "use new_page(), then page.goto(url)",
    "list_tabs": "read the pages attribute",
}


def _member(members: tuple[LocatorMember, ...], name: str) -> LocatorMember:
    return next(member for member in members if member.name == name)


def _close_contract(members: tuple[LocatorMember, ...]):
    """The `close` a SessionProtocol declares: one kernel operation."""
    return member_contract(
        _member(members, "close"), executor_kind=HandleMethodExecutorKind.KERNEL_CALL
    )


@builtin_handle
@call_members(SESSION_MEMBERS, skip=frozenset({"close"}))
class BrowserSession(RefusedMembers, ChainCarrier, SessionHandle):
    """Playwright's BrowserContext: the process, and the pages opened in it."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        availability=WORKERS_ONLY,
        handle_type="BrowserSession",
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "Own one browser process and its shared context of pages, by "
            "Playwright's BrowserContext names but only new_page(), close() "
            "and pages: its other members, such as cookies(), route() or "
            "expect_page(), raise AttributeError naming why and what to use. "
            f"{attributes_sentence(SESSION_MEMBERS)}"
        ),
        visible_prefix=BROWSER_TOOL_MODULE,
        resource_type="browser",
        identity_fields=("browser_id",),
        protocols=(
            SessionProtocol(
                close_operation="browser.close",
                method=_close_contract(SESSION_MEMBERS),
            ),
        ),
        custom_methods=method_contracts(SESSION_MEMBERS, skip=frozenset({"close"})),
    )
    refusals: ClassVar[Mapping[str, str]] = refusals_of(
        SESSION_MEMBERS, _REPLACED_ON_SESSION
    )

    browser_id: str = Field(default="", frozen=True)
    _pages: dict[str, PageHandle] = PrivateAttr(default_factory=dict)

    @property
    def pages(self) -> list[PageHandle]:
        """The live pages of this session, as of its last operation."""
        return list(self._pages.values())

    def scope(self) -> ChainScope:
        return ChainScope(browser_id=self.browser_id, page_id="", owner=self)

    def note_report(self, report: OperationReport) -> None:
        if report.pages is not None:
            self.note_pages(report.pages)

    def note_pages(self, page_ids: tuple[str, ...]) -> None:
        """Make `pages` the pages the Host says are live: adopt new ones, drop closed ones."""
        for page_id in page_ids:
            if page_id not in self._pages:
                self._pages[page_id] = self._new_page_handle(page_id)
        for page_id in tuple(self._pages):
            if page_id not in page_ids:
                self._pages[page_id].mark_session_closed()

    def forget_page(self, page_id: str) -> None:
        """Stop listing a page that has closed."""
        self._pages.pop(page_id, None)

    def mark_session_closed(self) -> None:
        """The process is gone, and every page under it with it."""
        super().mark_session_closed()
        for page in tuple(self._pages.values()):
            page.mark_session_closed()

    def adopt_page(self, page_id: str, report: OperationReport) -> PageHandle:
        page = self._pages.get(page_id)
        if page is None:
            page = self._pages[page_id] = self._new_page_handle(page_id)
        if report.page is not None:
            page.refresh(report.page)
        return page

    def _new_page_handle(self, page_id: str) -> PageHandle:
        handle = PageHandle(browser_id=self.browser_id, page_id=page_id)
        handle._session = self
        handle.mark_session_live()
        return handle


@builtin_handle
@input_attributes(PAGE_MEMBERS)
@call_members(PAGE_MEMBERS)
@chain_members(SCOPE_MEMBERS)
class PageHandle(RefusedMembers, ChainCarrier, SessionHandle):
    """Playwright's Page: one page in a browser session."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        availability=WORKERS_ONLY,
        handle_type="PageHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "Act on one page in a browser session by Playwright's Page names, "
            "with these differences: goto, reload, go_back and go_forward "
            "return a plain dict of url, status, status_text and ok, or None, "
            "not a Response; screenshot returns the saved file's path, not "
            "bytes; requests, console_messages and page_errors return plain "
            "dicts; every wait_for_* returns a BrowserWaitHandle at once, "
            "before the page meets it. A call that returns no Handle takes no "
            f"timeout argument and waits at most {IN_STEP_BOUND_MS} "
            "milliseconds. A wait_for_* call's timeout: "
            f"{timeout_sentence(durable=True)} "
            "A Playwright member not offered here, such as "
            "on(), route() or click(selector) on the page, raises "
            "AttributeError naming why and what to use. "
            f"{attributes_sentence(PAGE_MEMBERS)}"
        ),
        visible_prefix=PAGE_TOOL_MODULE,
        resource_type="browser_page",
        identity_fields=("browser_id", "page_id"),
        protocols=(
            SessionProtocol(
                close_operation=_member(PAGE_MEMBERS, "close").operation,
                method=_close_contract(PAGE_MEMBERS),
            ),
        ),
        custom_methods=method_contracts(PAGE_MEMBERS, skip=frozenset({"close"})),
        attributes=attribute_contracts(PAGE_MEMBERS),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="url",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        clip=120,
                    ),
                    HandleScalarProjection(
                        display_key="viewport_size",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        type_text="dict[str, int]",
                    ),
                )
            ),
        ),
    )
    refusals: ClassVar[Mapping[str, str]] = refusals_of(PAGE_MEMBERS, _REPLACED_ON_PAGE)

    url: str = ""
    viewport_size: dict[str, int] | None = None
    browser_id: str = Field(default="", frozen=True)
    page_id: str = Field(default="", frozen=True)
    _session: BrowserSession | None = PrivateAttr(default=None)

    def scope(self) -> ChainScope:
        return ChainScope(
            browser_id=self.browser_id,
            page_id=self.page_id,
            owner=self,
        )

    def is_closed(self) -> bool:
        """Whether the page is closed, as of this page's last operation."""
        return self.session is not SessionState.OPEN

    def mark_session_closed(self) -> None:
        """A closed page is no longer one of its session's pages."""
        super().mark_session_closed()
        if self._session is not None:
            self._session.forget_page(self.page_id)

    def refresh(self, state: PageState) -> None:
        """Take the values the Host read after its last call on this page."""
        self.url = state.url
        self.viewport_size = state.viewport_size
        if state.is_closed and self.session is SessionState.OPEN:
            self.mark_session_closed()

    def note_report(self, report: OperationReport) -> None:
        if report.page is not None:
            self.refresh(report.page)
        if self._session is not None:
            self._session.note_report(report)


@builtin_tool(module=BROWSER_TOOL_MODULE)
class BrowserTool(Tool):
    """Open a browser session at runtime."""

    contract = tool_contract(
        name="create",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"browser.create"}),
        ),
        description=(
            "Open a browser session, which Playwright has no call for because the "
            "Host launches the process. Pages are born from session.new_page(); "
            "this call takes no URL and does not mint a page."
        ),
        signature="await browser.create() -> BrowserSession",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="BrowserSession",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def create(self) -> BrowserSession:
        result = await self._ctx.sys_call("browser.create", {})
        if not isinstance(result, dict):
            raise RuntimeError(
                "browser.create: expected dict result from browser.create"
            )
        browser_id = str(result.get("browser_id") or "")
        if not browser_id:
            raise RuntimeError("browser.create: missing browser_id from browser.create")
        handle = BrowserSession(browser_id=browser_id)
        handle.mark_session_live()
        return handle

    async def __call__(self) -> BrowserSession:
        return await self.create()
