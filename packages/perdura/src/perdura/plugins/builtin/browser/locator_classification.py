"""One classification row for every public member of Playwright's `Locator`.

This table is the only per-member data a person writes. What a member is called,
what it takes and what it returns come from Playwright's own signatures, through
`generate_browser_locator_surface.py`. What only a person can decide is here:
whether a member is exposed as a chain step, a read, an action, a script or a
screenshot, what it may do to the page, which authority it needs, and, for a
member that is not exposed, why. A member Playwright has and this table lacks is
unreachable, and a row for a member Playwright no longer has stops the generator.
"""

from __future__ import annotations

from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.browser.locator_members import (
    SAVE_PATH_PARAMETER,
    ChainCall,
    JsonConstant,
    LocatorMemberKind,
    PermissionClass,
    ResultAdapter,
)
from pydantic import BaseModel, ConfigDict, model_validator


class ClassificationRow(BaseModel):
    """What a person decided about one Playwright member."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: LocatorMemberKind
    effect: ToolEffect | None = None
    permission: PermissionClass | None = None
    description: str = ""
    """Written before Playwright's own first paragraph; required when it has none."""

    replaces_playwright_prose: bool = False
    """Whether description stands alone, because Playwright's first paragraph
    describes a result this surface does not return."""

    reason: str = ""
    withheld: tuple[str, ...] = ()
    """Parameters Playwright has that the Agent surface does not offer."""

    defaults: dict[str, JsonConstant] = {}
    """Parameters whose default on the Agent surface is not Playwright's, and that
    default. The signature shows it and an omitted argument is sent as it."""

    annotations: dict[str, str] = {}
    """Parameter annotations the Agent sees when they are not Playwright's."""

    adapter: ResultAdapter = ResultAdapter.NONE
    returns: str = ""
    """The return type the Agent sees, when the adapter is what makes it not Playwright's."""

    waits: bool = False
    equals: ChainCall | None = None
    """For a Playwright property exposed as a chain attribute: the call Playwright
    builds it exactly as, when there is one. The generator checks the call."""

    info_entry: bool = False
    """Whether man('PageHandle') / man('LocatorHandle') shows this member's signature."""

    @model_validator(mode="after")
    def _consistent(self) -> ClassificationRow:
        if self.kind is LocatorMemberKind.EXCLUDED:
            if not self.reason:
                raise ValueError(f"{self.name}: an excluded member states why")
            if self.effect is not None or self.permission is not None:
                raise ValueError(f"{self.name}: an excluded member has no authority")
            if self.info_entry:
                raise ValueError(
                    f"{self.name}: an excluded member is not an info entry"
                )
            if self.defaults or self.annotations:
                raise ValueError(f"{self.name}: an excluded member has no parameters")
            return self
        if self.reason:
            raise ValueError(f"{self.name}: only an excluded member has a reason")
        if self.equals is not None and self.kind is not LocatorMemberKind.CHAIN:
            raise ValueError(f"{self.name}: only a chain attribute equals a chain call")
        if self.replaces_playwright_prose and not self.description:
            raise ValueError(
                f"{self.name}: a row that replaces Playwright's prose has a description"
            )
        if self.effect is None or self.permission is None:
            raise ValueError(
                f"{self.name}: an exposed member states effect and permission"
            )
        if self.kind in {
            LocatorMemberKind.CHAIN,
            LocatorMemberKind.STATE,
            LocatorMemberKind.HANDLE_ATTRIBUTE,
        }:
            if self.permission is not PermissionClass.LOCAL:
                raise ValueError(f"{self.name}: a local member needs no authority")
        elif self.permission is PermissionClass.LOCAL:
            raise ValueError(
                f"{self.name}: a call crosses the kernel and states its authority"
            )
        if self.kind in {
            LocatorMemberKind.ACTION,
            LocatorMemberKind.NAVIGATION,
            LocatorMemberKind.SCRIPT,
        } and (
            self.permission is not PermissionClass.GATED
            or self.effect is not ToolEffect.MUTATE
        ):
            raise ValueError(
                f"{self.name}: an action, navigation or script is gated and mutating"
            )
        if self.kind is LocatorMemberKind.PAGE_ACTION and (
            self.permission is not PermissionClass.OWN_RESOURCE
            or self.effect is not ToolEffect.MUTATE
        ):
            raise ValueError(
                f"{self.name}: a change to the Agent's own page is exempt and mutating"
            )
        if (
            self.adapter not in {ResultAdapter.SUMMARY, ResultAdapter.ASYNC_HANDLE}
            and self.returns
        ) or (self.adapter is ResultAdapter.SUMMARY and not self.returns):
            raise ValueError(
                f"{self.name}: a summary states its return type, and only a summary does"
            )
        if (
            self.adapter is ResultAdapter.ASYNC_HANDLE
            and self.returns != "BrowserWaitHandle"
        ):
            raise ValueError(
                f"{self.name}: an async Handle adapter returns BrowserWaitHandle"
            )
        return self


def chain_row(name: str, *, info_entry: bool = False) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.CHAIN,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        info_entry=info_entry,
    )


def chain_attribute_row(
    name: str, description: str, *, equals: ChainCall | None = None
) -> ClassificationRow:
    """A Playwright property that builds a locator from the selector alone."""
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.CHAIN,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.LOCAL,
        description=description,
        replaces_playwright_prose=True,
        equals=equals,
    )


def read_row(
    name: str,
    *,
    adapter: ResultAdapter = ResultAdapter.NONE,
    info_entry: bool = False,
    description: str = "",
    defaults: dict[str, JsonConstant] | None = None,
) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.OWN_RESOURCE,
        adapter=adapter,
        info_entry=info_entry,
        description=description,
        defaults=defaults or {},
        replaces_playwright_prose=bool(description),
    )


SAVED_SCREENSHOT = (
    f"saves the PNG, JPEG or WebP at {SAVE_PATH_PARAMETER}, or below "
    f"me.agentdir/screenshots/ when no {SAVE_PATH_PARAMETER} is given, and returns "
    "the absolute path it saved, not bytes. A relative path is under "
    "me.workspace. Your code writes the file, so a path it could not write "
    "with open(path, 'wb') is refused."
)
"""What both screenshot members say about where the image goes."""

AI_SNAPSHOT_DEFAULT: dict[str, JsonConstant] = {"mode": "ai"}
"""aria_snapshot's surface default: the snapshot whose refs are locators.

Playwright's own format is `mode='default'`, which the Agent passes explicitly.
"""


def action_row(
    name: str,
    *,
    info_entry: bool = False,
    annotations: dict[str, str] | None = None,
) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        info_entry=info_entry,
        annotations=annotations or {},
    )


def script_row(name: str, *, info_entry: bool = False) -> ClassificationRow:
    return ClassificationRow(
        name=name,
        kind=LocatorMemberKind.SCRIPT,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        info_entry=info_entry,
    )


def excluded_row(name: str, reason: str) -> ClassificationRow:
    return ClassificationRow(name=name, kind=LocatorMemberKind.EXCLUDED, reason=reason)


LIVE_OBJECT = (
    "returns a live Playwright object, which cannot be returned as an Agent value"
)
CALLBACK = "takes a callback function, which this surface cannot register"

LOCATOR_CLASSIFICATION: tuple[ClassificationRow, ...] = (
    chain_row("and_"),
    chain_row("describe"),
    chain_row("filter", info_entry=True),
    chain_row("frame_locator", info_entry=True),
    chain_row("get_by_alt_text"),
    chain_row("get_by_label"),
    chain_row("get_by_placeholder"),
    chain_row("get_by_role", info_entry=True),
    chain_row("get_by_test_id"),
    chain_row("get_by_text"),
    chain_row("get_by_title"),
    chain_row("locator", info_entry=True),
    chain_row("nth", info_entry=True),
    chain_row("or_"),
    chain_attribute_row(
        "first",
        "a locator of the first element the locator matches: the same as nth(0).",
        equals=ChainCall(method="nth", kwargs={"index": 0}),
    ),
    chain_attribute_row(
        "last",
        "a locator of the last element the locator matches: the same as nth(-1).",
        equals=ChainCall(method="nth", kwargs={"index": -1}),
    ),
    chain_attribute_row(
        "visible",
        "a locator of only the visible elements the locator matches: the same as "
        "filter(visible=True).",
        equals=ChainCall(method="filter", kwargs={"visible": True}),
    ),
    chain_attribute_row(
        "content_frame",
        "a locator into the iframe the locator matches, to select elements inside "
        "it: Playwright's own content_frame.",
    ),
    read_row("all", adapter=ResultAdapter.LOCATOR_LIST, info_entry=True),
    read_row("all_inner_texts"),
    read_row("all_text_contents"),
    read_row(
        "aria_snapshot",
        description=(
            "Reads the element's subtree as its accessibility tree. In mode='ai', "
            "the default here, every node carries a [ref=...] that is a locator, "
            "page.locator('aria-ref=' + ref); Playwright's own format is "
            "mode='default'. On a large subtree pass depth= first."
        ),
        defaults=AI_SNAPSHOT_DEFAULT,
        info_entry=True,
    ),
    read_row("bounding_box"),
    read_row("count", info_entry=True),
    read_row("get_attribute"),
    read_row("inner_html"),
    read_row("inner_text", info_entry=True),
    read_row("input_value"),
    read_row("is_checked"),
    read_row("is_disabled"),
    read_row("is_editable"),
    read_row("is_enabled"),
    read_row("is_hidden"),
    read_row("is_visible"),
    read_row("text_content", info_entry=True),
    ClassificationRow(
        name="wait_for",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait for the element to reach `state` and returns "
            "at once. Awaiting the Handle returns a bounded wait summary."
        ),
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    action_row("blur"),
    action_row("check"),
    action_row("clear"),
    action_row("click", info_entry=True),
    action_row("dblclick"),
    action_row("dispatch_event"),
    action_row("drag_to"),
    action_row(
        "fill",
        info_entry=True,
        annotations={"value": "str | OpaqueSecretRef"},
    ),
    action_row("focus"),
    action_row("hover"),
    action_row("press", info_entry=True),
    action_row("press_sequentially"),
    action_row("scroll_into_view_if_needed"),
    ClassificationRow(
        name="select_option",
        kind=LocatorMemberKind.ACTION,
        effect=ToolEffect.MUTATE,
        permission=PermissionClass.GATED,
        withheld=("element",),
    ),
    action_row("select_text"),
    action_row("set_checked"),
    action_row("tap"),
    action_row("type"),
    action_row("uncheck"),
    script_row("evaluate", info_entry=True),
    script_row("evaluate_all", info_entry=True),
    ClassificationRow(
        name="screenshot",
        kind=LocatorMemberKind.SCREENSHOT,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.OWN_RESOURCE,
        description=f"Takes a screenshot of the element, {SAVED_SCREENSHOT}",
        adapter=ResultAdapter.SAVED_FILE,
        info_entry=True,
        replaces_playwright_prose=True,
    ),
    excluded_row("element_handle", LIVE_OBJECT),
    excluded_row("element_handles", LIVE_OBJECT),
    excluded_row("evaluate_handle", LIVE_OBJECT),
    excluded_row("on", CALLBACK),
    excluded_row("once", CALLBACK),
    excluded_row("remove_listener", CALLBACK),
    excluded_row(
        "set_input_files",
        "reads files from the Host: a new authority this surface does not grant",
    ),
    excluded_row(
        "drop",
        "injects files and payloads from the Host: a new authority this surface "
        "does not grant",
    ),
    excluded_row(
        "highlight",
        "paints an overlay for debugging, which nothing the Agent can observe shows",
    ),
    excluded_row(
        "hide_highlight",
        "removes the debugging overlay highlight() paints, which is not offered",
    ),
    excluded_row(
        "normalize",
        "is computed by Perdura from the live page, so it is not a call the "
        "Agent recorded",
    ),
    excluded_row(
        "description",
        "is metadata Playwright keeps in the client; the Agent already holds "
        "what it passed to describe()",
    ),
    excluded_row("page", "returns the page the Agent already holds"),
    ClassificationRow(
        name="wait_for_function",
        kind=LocatorMemberKind.READ,
        effect=ToolEffect.OBSERVE,
        permission=PermissionClass.GATED,
        description=(
            "Starts a durable wait until expression, called with this locator's "
            "element and arg, returns a truthy value, and returns a "
            "BrowserWaitHandle immediately. The element is located again on every "
            "check, so a re-render does not end the wait. Awaiting the Handle returns the wait "
            "summary without a value; read the element after the wake. A "
            "throwing expression fails the wait."
        ),
        adapter=ResultAdapter.ASYNC_HANDLE,
        returns="BrowserWaitHandle",
        info_entry=True,
        replaces_playwright_prose=True,
    ),
)
