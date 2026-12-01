"""Generate the Agent-visible Locator, Page and session surfaces from Playwright.

The Agent's interface is Playwright's: the same member names, parameters, defaults
(except one a row declares) and return types. Nothing per member is written by
hand. This reads each public member of `playwright.async_api.Locator`, `Page` and `BrowserContext` -- its
signature, its type hints and the first prose paragraph of its docstring -- and
joins it with the one classification row a person wrote for it
(`perdura.plugins.builtin.browser.locator_classification` and `page_classification`).
The result is `locator_surface_generated.py`, which the sandbox and the Host both read.

`--check` writes nothing and fails when the committed module differs from a fresh
generation, exactly as the OpenAPI and Remote SDK generators do, so a Playwright
upgrade cannot change the surface unnoticed.
"""

from __future__ import annotations

import argparse
import collections.abc
import datetime
import functools
import inspect
import json
import operator
import re
import types
import typing
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

from datamodel_code_generator.format import CodeFormatter, Formatter
from datamodel_code_generator.types import PythonVersion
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
    ChainCall,
    InputDevice,
    JsonConstant,
    LocatorMember,
    LocatorMemberKind,
    MemberParameter,
    ParameterKind,
    PermissionClass,
    ResultAdapter,
)
from perdura.plugins.builtin.browser.operation_budget import timeout_sentence
from perdura.plugins.builtin.browser.page_classification import (
    PAGE_CLASSIFICATION,
    SESSION_CLASSIFICATION,
)
from playwright._impl._helper import DEFAULT_PLAYWRIGHT_TIMEOUT_IN_MILLISECONDS
from playwright.async_api import (
    BrowserContext,
    Frame,
    FrameLocator,
    Keyboard,
    Locator,
    Mouse,
    Page,
    Touchscreen,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
OUTPUT_PATH = (
    REPOSITORY_ROOT
    / "packages"
    / "perdura"
    / "src"
    / "perdura"
    / "plugins"
    / "builtin"
    / "browser"
    / "locator_surface_generated.py"
)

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
    """The generator cannot describe one Playwright member faithfully."""


@dataclass(frozen=True)
class Surface:
    """One Playwright class the Agent holds, its classification table and its module."""

    owner: type
    classification: tuple[ClassificationRow, ...]
    module: str
    input_device: InputDevice | None = None


LOCATOR_SURFACE = Surface(Locator, LOCATOR_CLASSIFICATION, LOCATOR_TOOL_MODULE)
PAGE_SURFACE = Surface(Page, PAGE_CLASSIFICATION, PAGE_TOOL_MODULE)
SESSION_SURFACE = Surface(BrowserContext, SESSION_CLASSIFICATION, BROWSER_TOOL_MODULE)
KEYBOARD_SURFACE = Surface(
    Keyboard, KEYBOARD_CLASSIFICATION, "browser.keyboard", InputDevice.KEYBOARD
)
MOUSE_SURFACE = Surface(Mouse, MOUSE_CLASSIFICATION, "browser.mouse", InputDevice.MOUSE)
TOUCHSCREEN_SURFACE = Surface(
    Touchscreen,
    TOUCHSCREEN_CLASSIFICATION,
    "browser.touchscreen",
    InputDevice.TOUCHSCREEN,
)


def public_members(owner: type) -> dict[str, object]:
    return {
        name: inspect.getattr_static(owner, name)
        for name in dir(owner)
        if not name.startswith("_")
    }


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
    if isinstance(annotation, type) and annotation in (Locator, FrameLocator):
        return "LocatorHandle"
    if annotation is Page:
        return "PageHandle"
    if isinstance(annotation, type) and annotation in (Keyboard, Mouse, Touchscreen):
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


def member_from(
    row: ClassificationRow,
    owner: type,
    playwright_member: object,
    module: str = LOCATOR_TOOL_MODULE,
) -> LocatorMember:
    prose = first_prose_paragraph(playwright_member, owner, row.name)
    if row.kind is LocatorMemberKind.EXCLUDED:
        return LocatorMember(
            name=row.name,
            module=module,
            kind=row.kind,
            effect=ToolEffect.OBSERVE,
            permission=PermissionClass.LOCAL,
            description=prose,
            reason=row.reason,
        )
    is_property = isinstance(playwright_member, property)
    if is_property and row.kind not in {
        LocatorMemberKind.HANDLE_ATTRIBUTE,
        LocatorMemberKind.STATE,
        LocatorMemberKind.CHAIN,
    }:
        raise SurfaceError(
            f"{owner.__name__}.{row.name}: a Playwright property is excluded, state "
            "the Agent reads, or a chain attribute, never a call"
        )
    if row.equals is not None and not is_property:
        raise SurfaceError(
            f"{owner.__name__}.{row.name}: only a Playwright property equals a "
            "chain call; a method is its own call"
        )
    described = (
        (row.description,)
        if row.replaces_playwright_prose
        else (
            row.description,
            prose,
        )
    )
    description = "\n\n".join(text for text in described if text)
    if not description:
        raise SurfaceError(
            f"{owner.__name__}.{row.name}: Playwright's docstring has no prose and "
            "its classification row carries no description"
        )
    if row.effect is None or row.permission is None:
        raise SurfaceError(f"{row.name}: an exposed member states its authority")
    function = (
        playwright_member.fget
        if isinstance(playwright_member, property)
        else playwright_member
    )
    if not callable(function):
        raise SurfaceError(f"{row.name}: Playwright's member is not callable")
    parameters = () if is_property else parameters_of(function, row)
    playwright_timeout = any(parameter.name == "timeout" for parameter in parameters)
    if playwright_timeout:
        durable = row.adapter is ResultAdapter.ASYNC_HANDLE
        description = f"{description}\n\n{timeout_sentence(durable=durable)}"
        if not durable:
            parameters = tuple(
                parameter for parameter in parameters if parameter.name != "timeout"
            )
    return LocatorMember(
        name=row.name,
        module=module,
        kind=row.kind,
        effect=row.effect,
        permission=row.permission,
        description=description,
        parameters=parameters,
        returns=_returned_type(row, function),
        adapter=row.adapter,
        waits=row.waits,
        info_entry=row.info_entry,
        attribute=is_property,
        equals=row.equals,
        playwright_timeout=playwright_timeout,
    )


def _check_equals(members: tuple[LocatorMember, ...], owner: type) -> None:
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
                f"{owner.__name__}.{member.name}: equals "
                f"{member.equals.method!r}, which is not an exposed chain method"
            )
        try:
            target.python_signature.bind(**member.equals.kwargs)
        except TypeError as error:
            raise SurfaceError(
                f"{owner.__name__}.{member.name}: equals "
                f"{member.equals.method}({member.equals.kwargs}), which does not "
                f"bind: {error}"
            ) from error


def build_members(surface: Surface = LOCATOR_SURFACE) -> tuple[LocatorMember, ...]:
    """Every public member of `surface.owner`, each joined with its one row."""
    name = surface.owner.__name__
    playwright_members = public_members(surface.owner)
    rows = {row.name: row for row in surface.classification}
    if len(rows) != len(surface.classification):
        raise SurfaceError(f"the {name} classification table names a member twice")
    stale = sorted(set(rows) - set(playwright_members))
    if stale:
        raise SurfaceError(
            f"the {name} classification table has rows for members Playwright "
            f"{version('playwright')} no longer has: {stale}"
        )
    unclassified = sorted(set(playwright_members) - set(rows))
    if unclassified:
        raise SurfaceError(
            f"Playwright {version('playwright')} has {name} members with no "
            f"classification row: {unclassified}"
        )
    members = tuple(
        member_from(
            rows[member], surface.owner, playwright_members[member], surface.module
        ).model_copy(update={"input_device": surface.input_device})
        for member in sorted(playwright_members)
    )
    _check_equals(members, surface.owner)
    return members


def build_scope_members() -> tuple[LocatorMember, ...]:
    """The chain members a Page and a Frame also have, as the Page declares them.

    A Page and a Frame are reached through the same calls, so `page.get_by_role`
    and `frame.get_by_role` are one member. Playwright's `Frame` must agree with
    `Page` on every one of them, or the generator stops.
    """
    page_members = public_members(Page)
    frame_members = public_members(Frame)
    scope: list[LocatorMember] = []
    for row in sorted(LOCATOR_CLASSIFICATION, key=lambda row: row.name):
        if row.kind is not LocatorMemberKind.CHAIN:
            continue
        if row.name not in page_members or row.name not in frame_members:
            continue
        on_page = member_from(row, Page, page_members[row.name])
        on_frame = member_from(row, Frame, frame_members[row.name])
        if (on_page.parameters, on_page.returns) != (
            on_frame.parameters,
            on_frame.returns,
        ):
            raise SurfaceError(f"Page.{row.name} and Frame.{row.name} disagree")
        scope.append(on_page)
    return tuple(scope)


def _literal(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


def _parameter_source(parameter: MemberParameter) -> str:
    default = (
        "" if parameter.default is None else f", default={_literal(parameter.default)}"
    )
    return (
        "MemberParameter("
        f"name={_literal(parameter.name)}, "
        f"kind=ParameterKind.{parameter.kind.name}, "
        f"required={parameter.required!r}, "
        f"annotation={_literal(parameter.annotation)}"
        f"{default}"
        "),"
    )


_MODULE_CONSTANTS = {
    PAGE_TOOL_MODULE: "PAGE_TOOL_MODULE",
    BROWSER_TOOL_MODULE: "BROWSER_TOOL_MODULE",
}


def _chain_call_source(call: ChainCall) -> str:
    kwargs = ", ".join(
        f"{_literal(name)}: {_literal(value)}" for name, value in call.kwargs.items()
    )
    return f"ChainCall(method={_literal(call.method)}, kwargs={{{kwargs}}})"


def _member_source(member: LocatorMember) -> str:
    lines = [
        "LocatorMember(",
        f"name={_literal(member.name)},",
    ]
    if member.module != LOCATOR_TOOL_MODULE:
        lines.append(
            f"module={_MODULE_CONSTANTS.get(member.module, _literal(member.module))},"
        )
    if member.input_device is not None:
        lines.append(f"input_device=InputDevice.{member.input_device.name},")
    lines.extend(
        [
            f"kind=LocatorMemberKind.{member.kind.name},",
            f"effect=ToolEffect.{member.effect.name},",
            f"permission=PermissionClass.{member.permission.name},",
            f"description={_literal(member.description)},",
        ]
    )
    if member.reason:
        lines.append(f"reason={_literal(member.reason)},")
    if member.parameters:
        lines.append("parameters=(")
        lines.extend(_parameter_source(parameter) for parameter in member.parameters)
        lines.append("),")
    lines.append(f"returns={_literal(member.returns)},")
    if member.adapter is not ResultAdapter.NONE:
        lines.append(f"adapter=ResultAdapter.{member.adapter.name},")
    if member.waits:
        lines.append("waits=True,")
    if member.info_entry:
        lines.append("info_entry=True,")
    if member.attribute:
        lines.append("attribute=True,")
    if member.equals is not None:
        lines.append(f"equals={_chain_call_source(member.equals)},")
    if member.playwright_timeout:
        lines.append("playwright_timeout=True,")
    lines.append("),")
    return "\n".join(lines)


def build_tables() -> dict[str, tuple[LocatorMember, ...]]:
    """Every table the generated module holds, by the name it holds it under."""
    return {
        "LOCATOR_MEMBERS": build_members(LOCATOR_SURFACE),
        "SCOPE_MEMBERS": build_scope_members(),
        "PAGE_MEMBERS": build_members(PAGE_SURFACE),
        "SESSION_MEMBERS": build_members(SESSION_SURFACE),
        "KEYBOARD_MEMBERS": build_members(KEYBOARD_SURFACE),
        "MOUSE_MEMBERS": build_members(MOUSE_SURFACE),
        "TOUCHSCREEN_MEMBERS": build_members(TOUCHSCREEN_SURFACE),
    }


def render_module(tables: dict[str, tuple[LocatorMember, ...]]) -> str:
    bodies = "\n\n".join(
        f"{name}: tuple[LocatorMember, ...] = (\n"
        + "\n".join(_member_source(member) for member in members)
        + "\n)"
        for name, members in tables.items()
    )
    source = (
        '"""The Agent-visible Locator, Page and session surfaces, generated from Playwright.\n\n'
        "Do not edit by hand. Regenerate with\n"
        "`tools/perdura_development/scripts/generation/generate_browser_locator_surface.py`;\n"
        "`--check` fails when this file differs from a fresh generation.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE\n"
        "from perdura.abi.tool.specification import ToolEffect\n"
        "from perdura.plugins.builtin.browser.locator_members import (\n"
        "    PAGE_TOOL_MODULE,\n"
        "    ChainCall,\n"
        "    InputDevice,\n"
        "    LocatorMember,\n"
        "    LocatorMemberKind,\n"
        "    MemberParameter,\n"
        "    ParameterKind,\n"
        "    PermissionClass,\n"
        "    ResultAdapter,\n"
        ")\n\n"
        f"PLAYWRIGHT_VERSION = {_literal(version('playwright'))}\n"
        '"""The Playwright release this surface was generated from."""\n\n'
        f"PLAYWRIGHT_DEFAULT_TIMEOUT_MS = {DEFAULT_PLAYWRIGHT_TIMEOUT_IN_MILLISECONDS}\n"
        '"""The timeout that release gives a call that names none, in milliseconds."""\n\n'
        f"{bodies}\n"
    )
    formatter = CodeFormatter(
        PythonVersion.PY_313,
        formatters=[Formatter.RUFF_CHECK, Formatter.RUFF_FORMAT],
    )
    return formatter.format_code(source).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    expected = render_module(build_tables())
    current = OUTPUT_PATH.read_text(encoding="utf-8") if OUTPUT_PATH.exists() else None
    if current == expected:
        return 0
    if arguments.check:
        raise SystemExit(
            "the Agent's browser surface is stale against Playwright "
            f"{version('playwright')}: "
            f"{OUTPUT_PATH.relative_to(REPOSITORY_ROOT).as_posix()}; run "
            "tools/perdura_development/scripts/generation/"
            "generate_browser_locator_surface.py and commit the result"
        )
    OUTPUT_PATH.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
