"""The Agent's Locator, Page and session: Playwright's own interface, held as data.

`LocatorHandle` carries no Playwright object. It carries the calls the Agent made
to reach it -- `page.get_by_role("button", name="Go").nth(0)` -- and every member
Playwright's `Locator` has that the classification table exposes. A member that
returns a locator extends the chain here and touches nothing outside the
sandbox; any other member is one kernel operation that hands the chain and the
arguments to the Host, which replays the chain on the real Playwright Page and
makes the call.

Which members exist, their parameters and their descriptions are not written
here: they are the tables of `locator_surface`. This module is the one
binder that turns each of them into a method, so a page, a locator and
a session share it.
"""

import inspect
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    handle_method_contract,
)
from perdura.plugins.builtin.browser.browser_gists import member_gist, member_outcome
from perdura.plugins.builtin.browser.browser_results import (
    OperationReport,
    oversized_read_error,
    report_of,
)
from perdura.plugins.builtin.browser.browser_wait import BrowserWaitHandle
from perdura.plugins.builtin.browser.locator_chain import (
    LocatorChain,
    LocatorStep,
    NestedChain,
    RegexValue,
    WireObject,
    WireValue,
    chain_from_canonical,
    dump_wire_arguments,
)
from perdura.plugins.builtin.browser.locator_members import (
    LOCATOR_TOOL_MODULE,
    SAVE_PATH_PARAMETER,
    LocatorMember,
    LocatorMemberKind,
    MemberParameter,
    ParameterKind,
    ResultAdapter,
    forward_arguments,
)
from perdura.plugins.builtin.browser.locator_surface import (
    INTROSPECTED,
    LOCATOR_MEMBERS,
)
from perdura.plugins.builtin.browser.operation_budget import (
    IN_STEP_BOUND_MS,
    timeout_sentence,
)
from perdura.plugins.tool.private_files import save_bytes_at, save_bytes_to_private
from perdura.primitive.secret_input import SecretInput
from pydantic import Field, PrivateAttr

type _ChainScopeOwner = ChainCarrier | None


@dataclass(frozen=True)
class ChainScope:
    """The page a chain is replayed on, and the calls made so far."""

    browser_id: str
    page_id: str
    steps: tuple[LocatorStep, ...] = ()
    owner: _ChainScopeOwner = field(default=None, compare=False, repr=False)
    """The handle whose page this chain is on, which each answer refreshes."""

    def target(self) -> tuple[str, str]:
        return (self.browser_id, self.page_id)

    def identity(self) -> JsonObject:
        if self.page_id:
            return {"browser_id": self.browser_id, "page_id": self.page_id}
        return {"browser_id": self.browser_id}


def to_wire(value: object, *, scope: ChainScope) -> WireValue:
    """One value the Agent passed, as data the Host can rebuild.

    A `LocatorHandle` crosses as the chain it records, and only when it belongs to
    the same page as the call it is passed to: a chain is replayed on
    one scope, so another scope's chain would mean something else there.
    """
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, OpaqueSecretRef):
        # The one reference spelling, as text: the boundary fills it in place.
        return str(value)
    if isinstance(value, re.Pattern):
        if not isinstance(value.pattern, str):
            raise TypeError("a bytes regular expression cannot be sent to the browser")
        return RegexValue(pattern=value.pattern, flags=value.flags)
    if isinstance(value, LocatorHandle):
        other = value.scope()
        if other.target() != scope.target():
            raise ValueError(
                "a locator argument must belong to the same page as the "
                "call it is passed to; this one was made on another, so it was "
                "refused before the browser was reached"
            )
        return NestedChain(steps=other.steps)
    if isinstance(value, Mapping):
        entries: dict[str, WireValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"an object sent to the browser needs string keys, not {key!r}"
                )
            entries[key] = to_wire(item, scope=scope)
        return WireObject(entries=entries)
    if isinstance(value, list | tuple):
        return [to_wire(item, scope=scope) for item in value]
    raise TypeError(
        f"a {type(value).__name__} cannot be sent to the browser; pass text, "
        "numbers, booleans, None, lists, dicts, a re.Pattern or a locator"
    )


def _wire_arguments(
    arguments: dict[str, object], scope: ChainScope
) -> dict[str, WireValue]:
    return {name: to_wire(value, scope=scope) for name, value in arguments.items()}


def _declare_signature(call: Callable[..., object], member: LocatorMember) -> None:
    """Show `inspect` Playwright's parameters where Playwright is installed."""
    if INTROSPECTED:
        receiver = inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD)
        call.__dict__["__signature__"] = inspect.Signature(
            [receiver, *member.python_signature.parameters.values()]
        )


def _chain_method(member: LocatorMember) -> Callable[..., object]:
    def extend(
        self: "ChainCarrier", *args: object, **kwargs: object
    ) -> "LocatorHandle":
        scope = self.scope()
        arguments = forward_arguments(member, args, dict(kwargs))
        step = LocatorStep(method=member.name, kwargs=_wire_arguments(arguments, scope))
        return LocatorHandle.chained(scope, (*scope.steps, step))

    extend.__name__ = member.name
    extend.__qualname__ = member.name
    extend.__doc__ = member.description
    _declare_signature(extend, member)
    return extend


def _chain_attribute(member: LocatorMember) -> property:
    """A Playwright property that builds a locator: read, never called.

    When Playwright builds it exactly as one chain call builds its result, reading
    it makes that call, so `.first` and `.nth(0)` are one handle. Otherwise the
    property itself is recorded and the Host reads Playwright's own.
    """

    equals = member.equals

    def read(self: "ChainCarrier") -> "LocatorHandle":
        if equals is not None:
            chained = getattr(self, equals.method)(**equals.kwargs)
            if not isinstance(chained, LocatorHandle):
                raise TypeError(f"{equals.method} did not extend the chain")
            return chained
        scope = self.scope()
        return LocatorHandle.chained(
            scope, (*scope.steps, LocatorStep(method=member.name))
        )

    read.__name__ = member.name
    read.__doc__ = member.description
    return property(read)


def attributes_sentence(members: tuple[LocatorMember, ...]) -> str:
    """The attributes Playwright declares as properties, which a catalog cannot list.

    `HandleMethodSpec` declares a call, so an attribute has no entry among a
    handle's methods. The handle's own description states each, from the row that
    classified it, so the Agent reads what the attribute is.
    """
    return "Attributes, not calls: " + " ".join(
        f"{member.name} is {member.description.split('\n\n')[0]}"
        for member in members
        if member.attribute
        and member.exposed
        and member.kind is not LocatorMemberKind.HANDLE_ATTRIBUTE
    )


class ChainCarrier:
    """What a handle offers the member methods: where it is, and what to do with an answer."""

    def scope(self) -> ChainScope:
        raise NotImplementedError

    def note_report(self, report: OperationReport) -> None:
        """Refresh what this handle reads locally from an answer; most read nothing."""
        del report

    def adopt_page(self, page_id: str, report: OperationReport) -> object:
        raise TypeError(f"{type(self).__name__} does not open pages")


def chain_members[CarrierT: ChainCarrier](
    members: tuple[LocatorMember, ...],
) -> Callable[[type[CarrierT]], type[CarrierT]]:
    """Give a handle class one method for each chain member in `members`.

    A page takes `SCOPE_MEMBERS` (`get_by_*`, `locator`,
    `frame_locator`); a locator takes every chain member of `Locator`. They share this one binder.
    """

    def install(carrier: type[CarrierT]) -> type[CarrierT]:
        for member in members:
            if member.kind is not LocatorMemberKind.CHAIN:
                continue
            setattr(
                carrier,
                member.name,
                _chain_attribute(member) if member.attribute else _chain_method(member),
            )
        return carrier

    return install


def _return_kind(member: LocatorMember) -> tuple[ToolReturnKind, str]:
    if member.adapter is ResultAdapter.ASYNC_HANDLE:
        # A durable wait returns its Handle at once and its result later.
        return ToolReturnKind.ASYNC_HANDLE, member.returns
    if member.returns == "LocatorHandle":
        return ToolReturnKind.HANDLE, "LocatorHandle"
    if member.returns == "list[LocatorHandle]":
        return ToolReturnKind.HANDLE_COLLECTION, "LocatorHandle"
    if member.returns == "PageHandle":
        return ToolReturnKind.HANDLE, "PageHandle"
    if member.returns == "None":
        return ToolReturnKind.NONE, ""
    return ToolReturnKind.VALUE, ""


def member_contract(
    member: LocatorMember,
    *,
    executor_kind: HandleMethodExecutorKind = HandleMethodExecutorKind.PYTHON_HANDLER,
) -> HandleMethodSpec:
    """The catalog entry of one exposed member: Playwright's, unchanged."""
    return_kind, return_handle_type = _return_kind(member)
    operations: frozenset[str] = frozenset()
    if member.kind is LocatorMemberKind.SCREENSHOT:
        operations = frozenset({member.operation, "file.show"})
    elif member.crosses_the_kernel:
        operations = frozenset({member.operation})
    return handle_method_contract(
        member.name,
        description=member.description,
        signature=member.signature_text,
        executor_kind=executor_kind,
        return_kind=return_kind,
        gist=member_gist(member),
        return_handle_type=return_handle_type,
        kernel_ops=operations,
        effect=member.effect,
        result_authority=MessageAuthority.EXTERNAL,
        secret_inputs=(
            (SecretInput(path="arguments.value", sink="browser.fill.value"),)
            if member.name == "fill"
            else ()
        ),
    )


def method_contracts(
    members: tuple[LocatorMember, ...], *, skip: frozenset[str] = frozenset()
) -> tuple[HandleMethodSpec, ...]:
    """The catalog entry of each exposed member a handle offers as a method.

    A member Playwright declares as a property is an attribute, not a call, and
    `HandleMethodSpec` can only declare a call, so it has no entry here: the
    handle's own description states it.
    """
    return tuple(
        member_contract(member)
        for member in members
        if member.exposed and not member.attribute and member.name not in skip
    )


def _require_carrier(handle: BaseHandle) -> ChainCarrier:
    if not isinstance(handle, ChainCarrier):
        raise RuntimeError("browser member tool bound to a handle that holds no scope")
    return handle


SCREENSHOT_IMAGE_TYPES: Mapping[str, tuple[str, str]] = {
    "jpeg": ("jpg", "image/jpeg"),
    "png": ("png", "image/png"),
    "webp": ("webp", "image/webp"),
}
"""Each `type` Playwright's screenshot takes, as the file name and the mime it is shown under."""

_DEFAULT_SCREENSHOT_IMAGE_TYPE = "png"

SCREENSHOT_SUFFIX_TYPES: Mapping[str, str] = {
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".webp": "webp",
}
"""The `type` Playwright takes from a save path's suffix when none is given."""


def _save_path(member: LocatorMember, arguments: dict[str, object]) -> str | None:
    """Take the save path out of a screenshot call: it never crosses to the Host.

    As in Playwright, a call that names a path and no `type` takes the type
    from the path's suffix, and a suffix that names no image type is refused.
    """
    given = arguments.pop(SAVE_PATH_PARAMETER, None)
    if given is None:
        return None
    path = given.__fspath__() if isinstance(given, os.PathLike) else given
    if not isinstance(path, str):
        raise TypeError(
            f"{member.operation}: {SAVE_PATH_PARAMETER} is a str or an "
            f"os.PathLike[str]; got {type(given).__qualname__!r}"
        )
    if "type" not in arguments:
        suffix = os.path.splitext(path)[1].lower()
        if suffix not in SCREENSHOT_SUFFIX_TYPES:
            raise ValueError(
                f"{member.operation}: {SAVE_PATH_PARAMETER} ends in {suffix!r}, "
                f"which names no image type; use one of "
                f"{sorted(SCREENSHOT_SUFFIX_TYPES)} or pass type="
            )
        arguments["type"] = SCREENSHOT_SUFFIX_TYPES[suffix]
    return path


async def _saved_screenshot(
    member: LocatorMember,
    arguments: dict[str, object],
    b64: object,
    save_path: str | None,
) -> str:
    """Save the bytes the Host returned, show them, and answer with the path."""
    if not isinstance(b64, str):
        raise ValueError(
            f"{member.operation} expected a base64-encoded string reply; "
            f"result_type={type(b64).__qualname__!r}"
        )
    requested = arguments.get("type")
    image_type = (
        requested if isinstance(requested, str) else _DEFAULT_SCREENSHOT_IMAGE_TYPE
    )
    extension, mime = SCREENSHOT_IMAGE_TYPES[image_type]
    ctx = get_sandbox_ctx()
    path = (
        save_bytes_to_private(
            private_root=ctx.private,
            subdir="screenshots",
            stem=member.module.rsplit(".", maxsplit=1)[-1],
            extension=extension,
            b64_data=b64,
        )
        if save_path is None
        else save_bytes_at(workdir=ctx.workdir, path=save_path, b64_data=b64)
    )
    await ctx.sys_call(
        "file.show",
        {
            "path": path,
            "page": 1,
            "mime": mime,
            "source_path": path,
        },
    )
    return path


async def _invoke(
    handle: ChainCarrier,
    member: LocatorMember,
    args: tuple[object, ...],
    kwargs: dict[str, object],
) -> object:
    scope = handle.scope()
    if (
        "timeout" in kwargs
        and member.adapter is not ResultAdapter.ASYNC_HANDLE
        and get_sandbox_ctx().run_id is not None
    ):
        raise TypeError(
            f"{member.operation}: got an unexpected keyword argument 'timeout'"
        )
    arguments = forward_arguments(member, args, kwargs)
    save_path = (
        _save_path(member, arguments)
        if member.adapter is ResultAdapter.SAVED_FILE
        else None
    )
    payload: JsonObject = {
        **scope.identity(),
        "arguments": dump_wire_arguments(_wire_arguments(arguments, scope)),
    }
    if scope.steps:
        payload["chain"] = LocatorChain(steps=scope.steps).model_dump(mode="json")
    answer = await get_sandbox_ctx().sys_call(member.operation, payload)
    if not isinstance(answer, dict):
        raise ValueError(
            f"{member.operation} expected an answer from the browser; "
            f"result_type={type(answer).__qualname__!r}"
        )
    report = report_of(answer)
    handle.note_report(report)
    if "too_large" in answer:
        raise oversized_read_error(
            call=member.operation, encoded_chars=int(answer["too_large"])
        )
    value = answer.get("value")
    if member.adapter is ResultAdapter.LOCATOR_LIST:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"{member.operation} expected a count from the browser; "
                f"result_type={type(value).__qualname__!r}"
            )
        return [
            LocatorHandle.chained(
                scope,
                (*scope.steps, LocatorStep(method="nth", kwargs={"index": index})),
            )
            for index in range(value)
        ]
    if member.adapter is ResultAdapter.SAVED_FILE:
        return await _saved_screenshot(member, arguments, value, save_path)
    if member.adapter is ResultAdapter.PAGE_HANDLE:
        if not isinstance(value, str):
            raise ValueError(
                f"{member.operation} expected a page identity from the browser; "
                f"result_type={type(value).__qualname__!r}"
            )
        return handle.adopt_page(value, report)
    if member.adapter is ResultAdapter.ASYNC_HANDLE:
        if not isinstance(value, dict):
            raise ValueError(
                f"{member.operation} expected a BrowserWaitHandle descriptor; "
                f"result_type={type(value).__qualname__!r}"
            )
        return BrowserWaitHandle.model_validate(value)
    return member_outcome(member, value)


def _member_call(member: LocatorMember) -> type[HandleTool]:
    """The call a member makes; a close answers the control status it left."""
    if member.adapter is ResultAdapter.CONTROL_STATUS:

        class StatusCall(HandleTool):
            async def __call__(self, *args: object, **kwargs: object) -> JsonObject:
                await _invoke(
                    _require_carrier(self._handle), member, args, dict(kwargs)
                )
                return control_status(ControlState.CLOSED)

        return StatusCall

    class ValueCall(HandleTool):
        async def __call__(self, *args: object, **kwargs: object) -> object:
            return await _invoke(
                _require_carrier(self._handle), member, args, dict(kwargs)
            )

    return ValueCall


def _call_tool(member: LocatorMember) -> type[HandleTool]:
    MemberCall = _member_call(member)
    MemberCall.__name__ = member.name
    MemberCall.__qualname__ = member.name
    _declare_signature(MemberCall.__call__, member)
    return MemberCall


def call_members[HandleT: BaseHandle](
    members: tuple[LocatorMember, ...], *, skip: frozenset[str] = frozenset()
) -> Callable[[type[HandleT]], type[HandleT]]:
    """Give a handle class one HandleTool for each member that is a kernel operation."""

    def install(handle_class: type[HandleT]) -> type[HandleT]:
        native_signatures: dict[str, str] = {}
        for member in members:
            if member.crosses_the_kernel and member.name not in skip:
                setattr(handle_class, member.name, _call_tool(member))
                if (
                    member.playwright_timeout
                    and member.adapter is not ResultAdapter.ASYNC_HANDLE
                ):
                    parameter = MemberParameter(
                        name="timeout",
                        kind=ParameterKind.KEYWORD_ONLY,
                        required=False,
                        annotation="float | None",
                        default=None,
                    )
                    native = member.model_copy(
                        update={"parameters": (*member.parameters, parameter)}
                    )
                    native_signatures[member.name] = native.signature_text
        handle_class.native_method_signatures = native_signatures
        return handle_class

    return install


class RefusedMembers:
    """What a handle says when an Agent reaches for a member it does not have.

    The members Playwright has and the classification table excludes, and the
    spellings this surface replaced, each answer with the reason and the call to
    use instead. Any other name is an ordinary missing attribute.
    """

    refusals: ClassVar[Mapping[str, str]] = {}

    def __getattr__(self, name: str) -> object:
        sentence = self.refusals.get(name)
        if sentence is not None:
            raise AttributeError(f"{type(self).__name__}.{name} {sentence}")
        fallback = getattr(super(), "__getattr__", None)
        if callable(fallback):
            return fallback(name)
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )


def refusals_of(
    members: tuple[LocatorMember, ...], replaced: Mapping[str, str]
) -> dict[str, str]:
    """A refusal for each excluded member, and one for each spelling replaced."""
    return {
        **{
            member.name: f"is not offered: it {member.reason}"
            for member in members
            if member.kind is LocatorMemberKind.EXCLUDED
        },
        **{
            name: f"is not a Playwright member: {use}" for name, use in replaced.items()
        },
    }


def _locator_contracts() -> tuple[HandleMethodSpec, ...]:
    return method_contracts(LOCATOR_MEMBERS)


@builtin_handle
@call_members(LOCATOR_MEMBERS)
@chain_members(LOCATOR_MEMBERS)
class LocatorHandle(RefusedMembers, ChainCarrier, BaseHandle):
    """Playwright's Locator, held as the chain of calls that reached it."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        availability=WORKERS_ONLY,
        handle_type="LocatorHandle",
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "A Playwright Locator on one page, held as the calls that "
            "reached it. Its members keep Playwright's names, but screenshot "
            "returns the saved file's path, not bytes, and wait_for and "
            "wait_for_function return a BrowserWaitHandle at once, before the "
            "page meets them. "
            "A call that returns no Handle takes no timeout argument and waits at "
            f"most {IN_STEP_BOUND_MS} milliseconds. "
            f"A wait_for call's timeout: {timeout_sentence(durable=True)} "
            f"{attributes_sentence(LOCATOR_MEMBERS)}"
        ),
        visible_prefix=LOCATOR_TOOL_MODULE,
        resource_type="browser_locator",
        identity_fields=("browser_id", "page_id", "chain"),
        lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW,
        custom_methods=_locator_contracts(),
    )
    refusals: ClassVar[Mapping[str, str]] = refusals_of(LOCATOR_MEMBERS, {})

    browser_id: str = Field(default="", frozen=True)
    page_id: str = Field(default="", frozen=True)
    chain: str = Field(frozen=True)
    _owner: ChainCarrier | None = PrivateAttr(default=None)

    @classmethod
    def chained(
        cls, scope: ChainScope, steps: tuple[LocatorStep, ...]
    ) -> "LocatorHandle":
        """The handle for `steps` on the page or frame `scope` names."""
        handle = cls(
            browser_id=scope.browser_id,
            page_id=scope.page_id,
            chain=LocatorChain(steps=steps).canonical(),
        )
        handle._owner = scope.owner
        return handle

    def scope(self) -> ChainScope:
        return ChainScope(
            browser_id=self.browser_id,
            page_id=self.page_id,
            steps=chain_from_canonical(self.chain).steps,
            owner=self._owner,
        )

    def note_report(self, report: OperationReport) -> None:
        if self._owner is not None:
            self._owner.note_report(report)
