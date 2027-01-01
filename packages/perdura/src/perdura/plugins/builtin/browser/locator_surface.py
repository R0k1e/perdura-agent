"""The Agent-visible Locator, Page and session surfaces: rules plus Playwright.

The classification rows are the whole list of callable members and state what
each may do. Signatures, return types and prose are read from the installed
Playwright when this module loads, so no per-member record is kept. Playwright is
installed on demand, and the sandbox never imports it: there a member carries only
what its row states, the sandbox forwards a call by parameter name, and the Host
binds it against Playwright's signature.

A Playwright member with no row is not offered. A row for a member Playwright no
longer has fails the load.
"""

import collections.abc
import datetime
import functools
import inspect
import operator
import re
import types
import typing
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.tool.control_status import CONTROL_STATUS_SHAPE
from perdura.abi.tool.specification import ToolEffect
from perdura.plugins.builtin.browser.browser_summaries import (
    NAVIGATION_RESPONSE_RETURNS,
)
from perdura.plugins.builtin.browser.input_classification import (
    KEYBOARD_CLASSIFICATION,
    MOUSE_CLASSIFICATION,
    TOUCHSCREEN_CLASSIFICATION,
)
from perdura.plugins.builtin.browser.locator_classification import (
    LOCATOR_CLASSIFICATION,
    ClassificationRow,
)
from perdura.plugins.builtin.browser.locator_members import (
    LOCATOR_TOOL_MODULE,
    PAGE_TOOL_MODULE,
    InputDevice,
    JsonConstant,
    LocatorMember,
    LocatorMemberKind,
    MemberParameter,
    ParameterKind,
    PermissionClass,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.page_classification import (
    PAGE_CLASSIFICATION,
    SESSION_CLASSIFICATION,
)

if typing.TYPE_CHECKING:
    from playwright import async_api as playwright
else:
    try:
        from playwright import async_api as playwright
    except ModuleNotFoundError:
        playwright = None

INTROSPECTED = playwright is not None
"""Whether the members carry Playwright's own signatures."""

PLAYWRIGHT_VERSION = "1.63.0"
"""The Playwright release the rows classify."""

_PROPERTIES = frozenset(
    {
        "content_frame",
        "first",
        "keyboard",
        "last",
        "mouse",
        "pages",
        "touchscreen",
        "url",
        "viewport_size",
        "visible",
    }
)
"""The members Playwright declares as properties, known without Playwright."""

_GET_BY = {
    "get_by_alt_text": ("text",),
    "get_by_label": ("text",),
    "get_by_placeholder": ("text",),
    "get_by_role": ("role",),
    "get_by_test_id": ("test_id",),
    "get_by_text": ("text",),
    "get_by_title": ("text",),
    "frame_locator": ("selector",),
}
_EVALUATE = {"evaluate": ("expression", "arg"), "wait_for_function": ("expression",)}
_POINT = ("x", "y")

# A compact description is bounded at 400 characters
# (`perdura.abi.tool.catalog._COMPACT_DESCRIPTION_CHAR_BUDGET`); a first paragraph
# longer than that is cut at the last complete sentence that fits.
DESCRIPTION_BUDGET = 400

# Playwright's `role` is a Literal of 82 names. Rendering it in every signature
# would cost more than it teaches, and an unknown role is answered by Playwright
# itself, so a Literal longer than this renders as its base type.
LITERAL_RENDER_LIMIT = 12

JSON_VALUE = "str | int | float | bool | None | list[object] | dict[str, object]"

_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_SECTION_HEADING = re.compile(r"^(Parameters|Returns) -{3,}")
_CITED_METHOD = re.compile(r"`[A-Za-z_][\w.]*\.([A-Za-z_]\w*)\([^`]*\)`")

# A member the Agent can call on some browser Handle. Playwright's prose also
# cites APIs the sandbox never exposes (`locator_assertions.to_match_aria_snapshot()`);
# a sentence citing one would teach a call that raises, so it is not carried.
EXPOSED_MEMBER_NAMES = frozenset(
    row.name
    for row in (
        *LOCATOR_CLASSIFICATION,
        *PAGE_CLASSIFICATION,
        *SESSION_CLASSIFICATION,
        *KEYBOARD_CLASSIFICATION,
        *MOUSE_CLASSIFICATION,
        *TOUCHSCREEN_CLASSIFICATION,
    )
    if row.kind is not LocatorMemberKind.EXCLUDED
)


def _cites_only_exposed_members(sentence: str) -> bool:
    return all(
        cited in EXPOSED_MEMBER_NAMES for cited in _CITED_METHOD.findall(sentence)
    )


class SurfaceError(Exception):
    """A row and the installed Playwright member do not describe one surface."""


@dataclass(frozen=True)
class Surface:
    """One Playwright class the Agent holds, its rows and its module."""

    owner: str
    classification: tuple[ClassificationRow, ...]
    module: str
    positional: dict[str, tuple[str, ...]]
    """Each member's positional parameter names: what forwards a call by name."""

    input_device: InputDevice | None = None


LOCATOR_SURFACE = Surface(
    "Locator",
    LOCATOR_CLASSIFICATION,
    LOCATOR_TOOL_MODULE,
    {
        **_GET_BY,
        **_EVALUATE,
        "and_": ("locator",),
        "describe": ("description",),
        "dispatch_event": ("type", "event_init"),
        "drag_to": ("target",),
        "evaluate_all": ("expression", "arg"),
        "fill": ("value",),
        "get_attribute": ("name",),
        "locator": ("selector_or_locator",),
        "nth": ("index",),
        "or_": ("locator",),
        "press": ("key",),
        "press_sequentially": ("text",),
        "select_option": ("value",),
        "set_checked": ("checked",),
        "type": ("text",),
    },
)
PAGE_SURFACE = Surface(
    "Page",
    PAGE_CLASSIFICATION,
    PAGE_TOOL_MODULE,
    {
        **_GET_BY,
        **_EVALUATE,
        "goto": ("url",),
        "inner_text": ("selector",),
        "locator": ("selector",),
        "set_viewport_size": ("viewport_size",),
        "wait_for_event": ("event",),
        "wait_for_load_state": ("state",),
        "wait_for_url": ("url",),
    },
)
SESSION_SURFACE = Surface(
    "BrowserContext", SESSION_CLASSIFICATION, BROWSER_TOOL_MODULE, {}
)
KEYBOARD_SURFACE = Surface(
    "Keyboard",
    KEYBOARD_CLASSIFICATION,
    "browser.keyboard",
    {
        "down": ("key",),
        "insert_text": ("text",),
        "press": ("key",),
        "type": ("text",),
        "up": ("key",),
    },
    InputDevice.KEYBOARD,
)
MOUSE_SURFACE = Surface(
    "Mouse",
    MOUSE_CLASSIFICATION,
    "browser.mouse",
    {
        "click": _POINT,
        "dblclick": _POINT,
        "move": _POINT,
        "wheel": ("delta_x", "delta_y"),
    },
    InputDevice.MOUSE,
)
TOUCHSCREEN_SURFACE = Surface(
    "Touchscreen",
    TOUCHSCREEN_CLASSIFICATION,
    "browser.touchscreen",
    {"tap": _POINT},
    InputDevice.TOUCHSCREEN,
)


def first_prose_paragraph(member: object, owner: type, name: str) -> str:
    """The first paragraph of Playwright's docstring that is not its title."""
    target = member.fget if isinstance(member, property) else member
    document = inspect.getdoc(target) or ""
    paragraphs = [" ".join(p.split()) for p in document.split("\n\n") if p.strip()]
    prose = [p for p in paragraphs if p != f"{owner.__name__}.{name}"]
    if not prose:
        return ""
    linked = _MARKDOWN_LINK.sub(r"\1", prose[0])
    if linked.startswith(("**Usage**", "**Details**")) or _SECTION_HEADING.match(
        linked
    ):
        return ""
    first = " ".join(
        sentence
        for sentence in _SENTENCE_END.split(linked)
        if _cites_only_exposed_members(sentence)
    )
    if len(first) <= DESCRIPTION_BUDGET:
        return first
    kept = ""
    for sentence in _SENTENCE_END.split(first):
        candidate = f"{kept} {sentence}".strip()
        if len(candidate) > DESCRIPTION_BUDGET:
            break
        kept = candidate
    if not kept:
        raise SurfaceError(
            f"{owner.__name__}.{name}: the first sentence of Playwright's docstring is "
            f"longer than {DESCRIPTION_BUDGET} characters; give its row a description"
        )
    return kept


def _is_callable_type(annotation: object) -> bool:
    """A function cannot cross from the sandbox, so a union's function arm is dropped."""
    return annotation is collections.abc.Callable or (
        typing.get_origin(annotation) is collections.abc.Callable
    )


def render_annotation(annotation: object, *, returned: bool) -> str:
    """One Playwright type hint as the Agent-facing signature text spells it."""
    if annotation is None or annotation is type(None):
        return "None"
    for scalar in (str, int, float, bool):
        if annotation is scalar:
            return scalar.__name__
    if annotation is typing.Any:
        return JSON_VALUE if returned else "object"
    if annotation is Path:
        return "pathlib.Path"
    if annotation in (playwright.Locator, playwright.FrameLocator):
        return "LocatorHandle"
    if annotation is playwright.Page:
        return "PageHandle"
    devices = (playwright.Keyboard, playwright.Mouse, playwright.Touchscreen)
    if isinstance(annotation, type) and annotation in devices:
        return f"{annotation.__name__}Handle"
    if isinstance(annotation, type) and typing.is_typeddict(annotation):
        hints = typing.get_type_hints(annotation)
        if returned:
            values = sorted(
                {render_annotation(v, returned=True) for v in hints.values()}
            )
            return f"dict[str, {' | '.join(values)}]"
        fields = ", ".join(
            f"{key}: {render_annotation(value, returned=False)}"
            for key, value in hints.items()
        )
        return "{" + fields + "}"
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType):
        members = [
            render_annotation(argument, returned=returned)
            for argument in arguments
            if argument is not datetime.timedelta and not _is_callable_type(argument)
        ]
        without_none = [text for text in members if text != "None"]
        ordered = [
            *dict.fromkeys(without_none),
            *(["None"] if "None" in members else []),
        ]
        return " | ".join(ordered)
    if origin is typing.Literal:
        if len(arguments) > LITERAL_RENDER_LIMIT:
            return "str"
        return "Literal[" + ", ".join(repr(argument) for argument in arguments) + "]"
    if origin in (list, collections.abc.Sequence):
        return f"list[{render_annotation(arguments[0], returned=returned)}]"
    if origin is dict:
        return "dict[str, object]"
    if origin is re.Pattern:
        return f"re.Pattern[{render_annotation(arguments[0], returned=returned)}]"
    if annotation is dict:
        return "dict[str, object]"
    raise SurfaceError(f"no rendering for the Playwright type hint {annotation!r}")


def _without_none(annotation: object) -> object:
    """The type hint a parameter with a non-None default is declared as."""
    if typing.get_origin(annotation) not in (typing.Union, types.UnionType):
        return annotation
    arms = tuple(arm for arm in typing.get_args(annotation) if arm is not type(None))
    return functools.reduce(operator.or_, arms)


def _literal_values(annotation: object) -> tuple[object, ...] | None:
    """The values a Literal type hint allows, or None when it is not one."""
    if typing.get_origin(annotation) is typing.Literal:
        return typing.get_args(annotation)
    return None


def _surface_default(
    row: ClassificationRow,
    name: str,
    parameter: inspect.Parameter,
    hint: object,
) -> JsonConstant:
    """The default a row declares for one parameter, checked against Playwright's."""
    declared = row.defaults[name]
    if parameter.default is inspect.Parameter.empty:
        raise SurfaceError(
            f"{row.name}.{name}: a surface default on a required parameter would "
            "make it optional"
        )
    if declared == parameter.default:
        raise SurfaceError(
            f"{row.name}.{name}: {declared!r} is Playwright's own default; a row "
            "declares only a default that differs from Playwright's"
        )
    allowed = _literal_values(_without_none(hint))
    if allowed is not None and declared not in allowed:
        raise SurfaceError(
            f"{row.name}.{name}: {declared!r} is not one of the Literal values "
            f"{list(allowed)}"
        )
    return declared


def parameters_of(
    function: typing.Callable[..., object], row: ClassificationRow
) -> tuple[MemberParameter, ...]:
    signature = inspect.signature(function)
    hints = typing.get_type_hints(function)
    unknown = set(row.withheld) - set(signature.parameters)
    if unknown:
        raise SurfaceError(f"{row.name}: withheld {sorted(unknown)} are not parameters")
    unknown_defaults = set(row.defaults) - (
        set(signature.parameters) - set(row.withheld)
    )
    if unknown_defaults:
        raise SurfaceError(
            f"{row.name}: surface defaults for {sorted(unknown_defaults)}, which are "
            "not parameters the Agent is offered"
        )
    unknown_annotations = set(row.annotations) - (
        set(signature.parameters) - set(row.withheld)
    )
    if unknown_annotations:
        raise SurfaceError(
            f"{row.name}: surface annotations for {sorted(unknown_annotations)}, "
            "which are not parameters the Agent is offered"
        )
    parameters: list[MemberParameter] = []
    for name, parameter in signature.parameters.items():
        if name == "self" or name in row.withheld:
            continue
        if parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD:
            kind = ParameterKind.POSITIONAL_OR_KEYWORD
        elif parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            kind = ParameterKind.KEYWORD_ONLY
        else:
            raise SurfaceError(f"{row.name}.{name}: {parameter.kind} cannot cross")
        hint = hints[name]
        if name in row.defaults:
            default = _surface_default(row, name, parameter, hint)
            hint = _without_none(hint)
            required = False
        else:
            required = parameter.default is inspect.Parameter.empty
            default = None if required else parameter.default
        if default is not None and type(default) not in (str, int, float, bool):
            raise SurfaceError(
                f"{row.name}.{name}: default {default!r} is neither None nor a "
                "JSON constant, so omitting the argument would change the call"
            )
        parameters.append(
            MemberParameter(
                name=name,
                kind=kind,
                required=required,
                annotation=row.annotations.get(name)
                or render_annotation(hint, returned=False),
                default=default,
            )
        )
    return tuple(parameters)


def _returned_type(row: ClassificationRow, function: object) -> str:
    """What the Agent's declaration says a member returns."""
    if row.adapter is ResultAdapter.SAVED_FILE:
        return "str"
    if row.adapter is ResultAdapter.SUMMARY:
        return row.returns
    if row.adapter is ResultAdapter.RESPONSE:
        return NAVIGATION_RESPONSE_RETURNS
    if row.adapter is ResultAdapter.CONTROL_STATUS:
        return CONTROL_STATUS_SHAPE.name
    if row.adapter is ResultAdapter.PAGE_HANDLE:
        return "PageHandle"
    if row.adapter is ResultAdapter.ASYNC_HANDLE:
        return "BrowserWaitHandle"
    if row.kind is LocatorMemberKind.CHAIN:
        return "LocatorHandle"
    return render_annotation(typing.get_type_hints(function)["return"], returned=True)


def _handle_type(row: ClassificationRow) -> str:
    """The Handle a member answers with, which its row alone decides."""
    if row.adapter is ResultAdapter.PAGE_HANDLE:
        return "PageHandle"
    if row.adapter is ResultAdapter.ASYNC_HANDLE:
        return "BrowserWaitHandle"
    if row.adapter is ResultAdapter.LOCATOR_LIST:
        return "list[LocatorHandle]"
    if row.kind is LocatorMemberKind.CHAIN:
        return "LocatorHandle"
    if row.kind is LocatorMemberKind.HANDLE_ATTRIBUTE:
        return f"{row.name.capitalize()}Handle"
    # Without Playwright's annotation: an action answers nothing, anything else a
    # value. `select_option` is the one action that answers the values it chose.
    if (
        row.kind in {LocatorMemberKind.ACTION, LocatorMemberKind.PAGE_ACTION}
        and row.adapter is ResultAdapter.NONE
        and row.name != "select_option"
    ):
        return "None"
    return "object"


def member_from(
    row: ClassificationRow, surface: Surface, *, introspect: bool = True
) -> LocatorMember:
    """One row, joined with Playwright's member of that name when it is installed."""
    owner = None
    found: object | None = None
    if introspect and playwright is not None:
        owner = getattr(playwright, surface.owner)
        found = inspect.getattr_static(owner, row.name, None)
        if found is None:
            raise SurfaceError(
                f"Playwright {version('playwright')} has no {surface.owner}."
                f"{row.name}, which a classification row names"
            )
    prose = "" if owner is None else first_prose_paragraph(found, owner, row.name)
    if row.kind is LocatorMemberKind.EXCLUDED:
        return LocatorMember(
            name=row.name,
            module=surface.module,
            kind=row.kind,
            effect=ToolEffect.OBSERVE,
            permission=PermissionClass.LOCAL,
            description=prose,
            reason=row.reason,
            input_device=surface.input_device,
        )
    if row.effect is None or row.permission is None:
        raise SurfaceError(f"{row.name}: an exposed member states its authority")
    described = (
        (row.description,)
        if row.replaces_playwright_prose
        else (row.description, prose)
    )
    description = "\n\n".join(text for text in described if text)
    is_property = row.name in _PROPERTIES
    function = found.fget if isinstance(found, property) else found
    parameters: tuple[MemberParameter, ...] = ()
    returns = _handle_type(row)
    if owner is not None:
        if isinstance(found, property) != is_property:
            raise SurfaceError(f"{row.name}: Playwright's property-ness changed")
        if not description:
            raise SurfaceError(
                f"{surface.owner}.{row.name}: Playwright's docstring has no prose "
                "and its classification row carries no description"
            )
        if not callable(function):
            raise SurfaceError(f"{row.name}: Playwright's member is not callable")
        if not is_property:
            parameters = parameters_of(function, row)
        returns = _returned_type(row, function)
    playwright_timeout = any(parameter.name == "timeout" for parameter in parameters)
    if playwright_timeout and row.adapter is not ResultAdapter.ASYNC_HANDLE:
        # The Handle states the timeout once; only a durable wait declares it.
        parameters = tuple(p for p in parameters if p.name != "timeout")
    return LocatorMember(
        name=row.name,
        module=surface.module,
        input_device=surface.input_device,
        kind=row.kind,
        effect=row.effect,
        permission=row.permission,
        description=description or row.name,
        parameters=parameters,
        positional=surface.positional.get(row.name, ()),
        defaults=row.defaults,
        returns=returns,
        adapter=row.adapter,
        waits=row.waits,
        info_entry=row.info_entry,
        attribute=is_property,
        equals=row.equals,
        playwright_timeout=playwright_timeout,
    )


def _check_equals(members: tuple[LocatorMember, ...], owner: str) -> None:
    """A chain attribute that equals a call names an exposed chain method that binds.

    The equivalence itself -- that Playwright builds the property exactly as the
    call builds its result -- is read from Playwright's source when the row is
    written, and proved against a live browser by the lifecycle test.
    """
    by_name = {member.name: member for member in members}
    for member in members:
        if member.equals is None:
            continue
        target = by_name.get(member.equals.method)
        if (
            target is None
            or target.kind is not LocatorMemberKind.CHAIN
            or target.attribute
        ):
            raise SurfaceError(
                f"{owner}.{member.name}: equals "
                f"{member.equals.method!r}, which is not an exposed chain method"
            )
        try:
            target.python_signature.bind(**member.equals.kwargs)
        except TypeError as error:
            raise SurfaceError(
                f"{owner}.{member.name}: equals "
                f"{member.equals.method}({member.equals.kwargs}), which does not "
                f"bind: {error}"
            ) from error


def build_members(
    surface: Surface, *, introspect: bool = True
) -> tuple[LocatorMember, ...]:
    """One member per row, by name."""
    rows = {row.name: row for row in surface.classification}
    if len(rows) != len(surface.classification):
        raise SurfaceError(f"the {surface.owner} rows name a member twice")
    members = tuple(
        member_from(rows[name], surface, introspect=introspect) for name in sorted(rows)
    )
    if introspect and playwright is not None:
        _check_equals(members, surface.owner)
    return members


LOCATOR_MEMBERS = build_members(LOCATOR_SURFACE)
PAGE_MEMBERS = build_members(PAGE_SURFACE)
SESSION_MEMBERS = build_members(SESSION_SURFACE)
KEYBOARD_MEMBERS = build_members(KEYBOARD_SURFACE)
MOUSE_MEMBERS = build_members(MOUSE_SURFACE)
TOUCHSCREEN_MEMBERS = build_members(TOUCHSCREEN_SURFACE)

_SCOPE_NAMES = frozenset({*_GET_BY, "locator"})
SCOPE_MEMBERS = tuple(
    member.model_copy(update={"module": LOCATOR_TOOL_MODULE})
    for member in PAGE_MEMBERS
    if member.name in _SCOPE_NAMES
)
"""The chain members a Page and a Frame share, as the Page declares them."""
