"""What one Playwright member is, as data the Agent surface is built from.

The Agent-visible Locator, Page and session interfaces are Playwright's own.
`locator_surface` builds one table per Playwright class from the classification
row each member has and, where Playwright is installed, its signature and
docstring. This module owns the shape of that data, the naming of an Agent
call's arguments in the sandbox and their binding to Playwright's parameters on
the Host.
"""

from __future__ import annotations

import inspect
from enum import StrEnum

from perdura.abi.tool.specification import ToolEffect
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)

LOCATOR_TOOL_MODULE = "browser.locator"
PAGE_TOOL_MODULE = "browser.page"

NAVIGATION_URL_PARAMETER = "url"
"""Playwright's parameter naming where ``goto`` takes the page."""

JsonConstant = StrictStr | StrictInt | StrictFloat | StrictBool | None

SAVE_PATH_PARAMETER = "path"
"""Playwright's parameter naming where a screenshot is saved.

The Task's own process writes the file there, so the name never crosses to the
Host: the sandbox takes it out of the call and the Host refuses one that arrives.
"""


class InputDevice(StrEnum):
    KEYBOARD = "keyboard"
    MOUSE = "mouse"
    TOUCHSCREEN = "touchscreen"


class LocatorMemberKind(StrEnum):
    """How the Agent surface treats one Playwright member."""

    HANDLE_ATTRIBUTE = "handle_attribute"
    CHAIN = "chain"
    """Returns a locator: recorded in the sandbox, no syscall."""

    READ = "read"
    """Returns a JSON value from the page."""

    ACTION = "action"
    """Changes the page."""

    NAVIGATION = "navigation"
    """Takes the page to a destination: gated, and given the time a page load needs."""

    PAGE_ACTION = "page_action"
    """Changes the Agent's own page or session without reaching a destination."""

    SCRIPT = "script"
    """Runs the Agent's JavaScript in the page."""

    SCREENSHOT = "screenshot"
    """Returns an image, saved as a file in the Agent's private directory."""

    STATE = "state"
    """What the sandbox already knows about the object: read locally, no syscall.

    Playwright answers these from the client, synchronously, so they cannot make a
    call. Each operation's result carries the current values, and this member
    reads the last ones it was given.
    """

    EXCLUDED = "excluded"
    """Not reachable, for a stated reason."""


class PermissionClass(StrEnum):
    """Which authority a member's kernel operation needs."""

    LOCAL = "local"
    """No operation at all: the member is recorded or read in the sandbox."""

    OWN_RESOURCE = "own_resource"
    """A held page operation whose ownership enters the object resolver."""

    GATED = "gated"
    """An effect whose prepared targets require the declared object access."""


class ResultAdapter(StrEnum):
    """How a result that is not Playwright's own type is made into one."""

    NONE = "none"

    LOCATOR_LIST = "locator_list"
    """The Host answers with the count; the sandbox builds `nth(i)` handles."""

    SAVED_FILE = "saved_file"
    """The Host answers with base64 bytes; the sandbox saves them and returns the path."""

    RESPONSE = "response"
    """Playwright answers with a live Response or None; the Host answers with its facts or None."""

    SUMMARY = "summary"
    """Playwright answers with live objects; the Host answers with plain dicts of them."""

    CONTROL_STATUS = "control_status"
    """Playwright's close answers None; the Agent gets the control status the close left."""

    PAGE_HANDLE = "page_handle"
    """The Host answers with a page's identity; the sandbox builds its handle."""

    ASYNC_HANDLE = "async_handle"
    """The Host starts durable work and the sandbox builds its result Handle."""


class ParameterKind(StrEnum):
    POSITIONAL_OR_KEYWORD = "positional_or_keyword"
    KEYWORD_ONLY = "keyword_only"


class MemberParameter(BaseModel):
    """One parameter, as Playwright declares it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: ParameterKind
    required: bool
    annotation: str
    default: JsonConstant = None

    def declaration(self) -> str:
        text = f"{self.name}: {self.annotation}"
        if self.required:
            return text
        return f"{text} = {self.default!r}"


class ChainCall(BaseModel):
    """The one chain call a Playwright property is built exactly as.

    Playwright builds `Locator.first` as `nth(0)` builds its result: the same
    constructor with the same arguments. Reading such a property records this
    call, so the property and the call are one locator with one identity.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    kwargs: dict[str, JsonConstant] = {}


class LocatorMember(BaseModel):
    """One public member of a Playwright class and how it is exposed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    input_device: InputDevice | None = None
    module: str = LOCATOR_TOOL_MODULE
    """The Tool module the member belongs to, which names its kernel operation."""

    kind: LocatorMemberKind
    effect: ToolEffect
    permission: PermissionClass
    description: str
    reason: str = ""
    parameters: tuple[MemberParameter, ...] = ()
    """Playwright's parameters; empty where Playwright is not installed."""

    positional: tuple[str, ...] = ()
    """The parameter names a call may give by position, in order."""

    defaults: dict[str, JsonConstant] = {}
    """The surface's own defaults, sent when the call gives no value."""

    returns: str = "None"
    adapter: ResultAdapter = ResultAdapter.NONE
    waits: bool = False
    """Its purpose is to wait, so a call with no timeout waits longer than an action."""

    info_entry: bool = False
    """Whether the Handle info page shows this member's signature."""

    attribute: bool = False
    """Playwright declares it a property: the Agent reads it as an attribute, not a call."""

    equals: ChainCall | None = None
    """For a chain attribute: the call Playwright builds it exactly as, if there is one.

    With none, the attribute is recorded as its own step and the Host reads it.
    """

    playwright_timeout: bool = False
    """Playwright's method takes timeout, even when the Agent-visible signature does not."""

    @property
    def exposed(self) -> bool:
        return self.kind is not LocatorMemberKind.EXCLUDED

    @property
    def operation(self) -> str:
        """The kernel operation, named from the module and the member alone."""
        return f"{self.module}.{self.name}"

    @property
    def crosses_the_kernel(self) -> bool:
        """Whether the member is one kernel operation, not recorded or read locally."""
        return self.kind not in {
            LocatorMemberKind.HANDLE_ATTRIBUTE,
            LocatorMemberKind.CHAIN,
            LocatorMemberKind.STATE,
            LocatorMemberKind.EXCLUDED,
        }

    @property
    def parameter_list(self) -> str:
        """Playwright's parameters, as the catalog and a refusal both spell them."""
        positional = [
            p.declaration()
            for p in self.parameters
            if p.kind is ParameterKind.POSITIONAL_OR_KEYWORD
        ]
        keyword_only = [
            p.declaration()
            for p in self.parameters
            if p.kind is ParameterKind.KEYWORD_ONLY
        ]
        parameters = [*positional]
        if keyword_only:
            parameters.extend(["*", *keyword_only])
        return ", ".join(parameters)

    @property
    def signature_text(self) -> str:
        """The declaration the catalog renders: Playwright's parameters, unchanged."""
        # A durable wait submits on call and returns its Handle without await.
        prefix = (
            "async def"
            if self.crosses_the_kernel
            and self.adapter is not ResultAdapter.ASYNC_HANDLE
            else "def"
        )
        return f"{prefix} {self.name}({self.parameter_list}) -> {self.returns}"

    @property
    def python_signature(self) -> inspect.Signature:
        """The parameters as `inspect` sees them, without a receiver."""
        return inspect.Signature(
            [
                inspect.Parameter(
                    parameter.name,
                    (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD
                        if parameter.kind is ParameterKind.POSITIONAL_OR_KEYWORD
                        else inspect.Parameter.KEYWORD_ONLY
                    ),
                    default=(
                        inspect.Parameter.empty
                        if parameter.required
                        else parameter.default
                    ),
                )
                for parameter in self.parameters
            ]
        )


def forward_arguments(
    member: LocatorMember,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> dict[str, object]:
    """Name one call's arguments for the Host, which binds them to Playwright.

    A value of `None` means "not given", so two calls that differ only in how
    they spell the same arguments (positional or by name) come out equal.
    """
    names = member.positional
    if len(args) > len(names):
        raise TypeError(
            f"{member.operation}: takes {len(names)} positional arguments "
            f"({', '.join(names)}) but {len(args)} were given"
        )
    named = dict(zip(names, args, strict=False))
    repeated = sorted(named.keys() & kwargs.keys())
    if repeated:
        raise TypeError(f"{member.operation}: got {repeated} twice")
    given = {name: value for name, value in {**named, **kwargs}.items()}
    return {
        **member.defaults,
        **{name: value for name, value in given.items() if value is not None},
    }


def bind_member_arguments(
    member: LocatorMember,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> dict[str, object]:
    """Bind one call to Playwright's parameters, keyed by parameter name.

    A parameter left at `None` is dropped, so it means "not given" everywhere the
    call is recorded, and two calls that differ only in how they spell the same
    arguments (positional or by name) come out equal. A call that does not bind
    is refused with the member's own parameter list. A parameter whose declared
    default is not `None` is sent as that default when not given, so Playwright
    receives what the signature shows.
    """
    try:
        bound = member.python_signature.bind(*args, **kwargs)
    except TypeError as error:
        raise TypeError(
            f"{member.operation}: {error}; {member.name} takes "
            f"({member.parameter_list})"
        ) from error
    bound.apply_defaults()
    declared = {parameter.name: parameter.default for parameter in member.parameters}
    arguments = {
        name: declared[name] if value is None else value
        for name, value in bound.arguments.items()
    }
    return {name: value for name, value in arguments.items() if value is not None}
