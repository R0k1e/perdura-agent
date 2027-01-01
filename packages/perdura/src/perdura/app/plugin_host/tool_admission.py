"""Admit a Tool or Handle class: its implementation must keep its contract.

Only the admission child and the shipped-declaration build run this. A Host
registers the admitted specs and never compares them with a class again.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

from perdura.abi.plugin.declaration_document import PluginHandleClassSpec
from perdura.abi.plugin.declarations import (
    tool_class_spec,
)
from perdura.abi.plugin.sandbox_bindings import (
    ClassBindingSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.security import secret_parameter_names
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.handle import (
    BaseHandle,
    ResultCapability,
)
from perdura.abi.tool.registration import validate_handle_attributes
from perdura.abi.tool.specification import (
    HandleSpec,
    ToolSpec,
)
from perdura.abi.tool.submitted_handle import submits_on_call

if TYPE_CHECKING:
    pass


def require_handle_class(handle_type: type) -> type[BaseHandle]:
    """Return one registered handle class as its declared ABI base type."""

    if isinstance(handle_type, type) and issubclass(handle_type, BaseHandle):
        return handle_type
    raise TypeError(
        "handle_class_spec: handle class must derive from the "
        f"ABI BaseHandle; class={handle_type.__module__}.{handle_type.__name__}"
    )


class _DeclaredCallForm(StrEnum):
    """One argument-passing form a declared signature entitles a caller to use."""

    POSITIONAL_AS_DECLARED = "positional-as-declared"
    EVERY_ARGUMENT_BY_NAME = "every-argument-by-name"


class _DeclaredCall(NamedTuple):
    """The call shape one agent-visible signature string promises."""

    positional: tuple[str, ...]
    keyword_only: tuple[str, ...]


_SIGNATURE_OPENERS = frozenset("([{")
_SIGNATURE_CLOSERS = frozenset(")]}")
_SIGNATURE_QUOTES = frozenset("'\"")


def _signature_parameter_text(label: str, signature: str) -> str:
    """Return the text inside a declared signature's call parentheses.

    The declared return type carries its own parentheses for handle
    constructors, so the parameter list is the first balanced group and not
    everything up to the last close paren.
    """

    start = signature.find("(")
    if start < 0:
        raise ValueError(
            f"{label}: declared signature has no call parentheses; "
            f"signature={signature!r}"
        )
    depth = 0
    quote = ""
    for index in range(start, len(signature)):
        char = signature[index]
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in _SIGNATURE_QUOTES:
            quote = char
            continue
        if char in _SIGNATURE_OPENERS:
            depth += 1
            continue
        if char in _SIGNATURE_CLOSERS:
            depth -= 1
            if depth == 0:
                return signature[start + 1 : index]
    raise ValueError(
        f"{label}: declared signature has unbalanced call parentheses; "
        f"signature={signature!r}"
    )


def _split_declared_parameters(text: str) -> tuple[str, ...]:
    """Split a declared parameter list on its top-level commas.

    Defaults and annotations nest their own brackets and quotes
    (``list[object] = []``, ``target: str = 'all'``), so commas only separate
    parameters at depth zero and outside a string.
    """

    parameters: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in _SIGNATURE_QUOTES:
            quote = char
            current.append(char)
            continue
        if char in _SIGNATURE_OPENERS:
            depth += 1
        elif char in _SIGNATURE_CLOSERS:
            depth -= 1
        elif char == "," and depth == 0:
            parameters.append("".join(current))
            current = []
            continue
        current.append(char)
    parameters.append("".join(current))
    return tuple(item.strip() for item in parameters if item.strip())


def _declared_call(label: str, signature: str) -> _DeclaredCall:
    """Read which parameters a declared signature says may be passed positionally."""

    positional: list[str] = []
    keyword_only: list[str] = []
    past_star = False
    for parameter in _split_declared_parameters(
        _signature_parameter_text(label, signature)
    ):
        if parameter == "/":
            continue
        if parameter.startswith("*"):
            past_star = True
            continue
        name = parameter.split(":", 1)[0].split("=", 1)[0].strip()
        if past_star:
            keyword_only.append(name)
            continue
        positional.append(name)
    return _DeclaredCall(tuple(positional), tuple(keyword_only))


def _promised_calls(
    declared: _DeclaredCall,
) -> tuple[tuple[_DeclaredCallForm, tuple[str, ...], tuple[str, ...]], ...]:
    """Enumerate the argument forms a declared signature entitles a caller to write."""

    every_name = (*declared.positional, *declared.keyword_only)
    return (
        (
            _DeclaredCallForm.POSITIONAL_AS_DECLARED,
            declared.positional,
            declared.keyword_only,
        ),
        (_DeclaredCallForm.EVERY_ARGUMENT_BY_NAME, (), every_name),
    )


def _implementation_call_target(
    implementation: Callable[..., object],
) -> Callable[..., object]:
    """Resolve one agent-visible callable's implementation to its call target.

    A tool and a handle-method class both carry their call shape on
    ``__call__``; ``scope`` (and any other plain-function handle method) is
    the target itself. Every reader that needs the implementation "as a
    function" -- to read its parameters or to ask whether it is a coroutine
    function -- resolves it through this one rule so the two questions can
    never disagree about which callable they mean.
    """

    return (
        implementation.__call__ if inspect.isclass(implementation) else implementation
    )


def _implementation_signature(
    implementation: Callable[..., object],
) -> inspect.Signature:
    """Read one agent-visible callable's parameters without its receiver.

    A tool and a handle method are both classes whose ``__call__`` carries the
    call shape, while ``scope`` is a plain function; all three are read unbound,
    so the receiver is dropped explicitly rather than by instantiating.
    """

    target = _implementation_call_target(implementation)
    signature = inspect.signature(target)
    parameters = tuple(signature.parameters.values())
    if parameters and parameters[0].name == "self":
        return signature.replace(parameters=parameters[1:])
    return signature


def _require_declared_call_form_matches_implementation(
    *,
    handle_type: str,
    method_name: str,
    declared_signature: str,
    implementation: Callable[..., object],
    submits: bool,
) -> None:
    """Refuse a Handle method whose declared ``async def``/``def`` disagrees.

    A method that submits work with an end is declared ``def`` over an
    asynchronous implementation when its call returns the Handle at once, and
    ``async def`` when the call is awaited for the committed Handle.

    This is the comparison ``register_tool`` already makes for a Tool's
    ``await`` prefix (CAP-009), extended to Handle-method registration, which
    made no such comparison before this check existed. The implementation
    compared is the method class's ``__call__`` where the declared method is a
    class, and the function itself where it is a plain function -- the same
    resolution ``_implementation_signature`` already applies, reused here
    rather than re-derived.
    """

    target = _implementation_call_target(implementation)
    implementation_is_async = inspect.iscoroutinefunction(target)
    signature_is_async = declared_signature.startswith("async def ")
    expected_async = implementation_is_async and not submits
    if signature_is_async is not expected_async or (
        submits and not implementation_is_async
    ):
        expected_form = "async def <name>(...)" if expected_async else "def <name>(...)"
        raise ValueError(
            "handle_class_spec callable syntax mismatch: "
            f"handle={handle_type!r}, method={method_name!r}, "
            f"implementation_async={implementation_is_async!r}, "
            f"signature={declared_signature!r}, expected_form={expected_form!r}"
        )


def _require_declared_calls_bind(
    *,
    location: str,
    label: str,
    declared_signature: str,
    implementation: Callable[..., object],
) -> None:
    """Reject a registration whose implementation narrows its declared call.

    An Agent only ever has the signature string: a parameter shown before ``*``
    promises the argument may be written positionally, and every named parameter
    promises the same name works as a keyword. An implementation that narrows
    either promise answers its own documented call with ``TypeError``, and no
    caller written against the implementation would ever notice.
    """

    signature = _implementation_signature(implementation)
    declared = _declared_call(f"{location}: {label}", declared_signature)
    violations: list[str] = []
    for form, positional, by_name in _promised_calls(declared):
        arguments = ", ".join(
            (
                *("<value>" for _ in positional),
                *(f"{argument}=<value>" for argument in by_name),
            )
        )
        try:
            signature.bind(
                *(object() for _ in positional),
                **{argument: object() for argument in by_name},
            )
        except TypeError as error:
            violations.append(
                f"  form:           {form.value}\n"
                f"  declared:       {declared_signature}\n"
                f"  implementation: {signature}\n"
                f"  attempted:      {label}({arguments})\n"
                f"  rejected with:  {type(error).__name__}: {error}"
            )
    if not violations:
        return
    raise ValueError(
        f"{location}: the implementation rejects a call its declared signature "
        f"promises; callable={label!r}\n" + "\n---\n".join(violations)
    )


def validated_tool_class_spec(tool_type: type[Tool], *, module: str) -> ToolClassSpec:
    """Validate a Tool implementation against every call its contract promises."""
    contract = getattr(tool_type, "contract", None)
    if not isinstance(contract, ToolSpec):
        raise TypeError("An admitted Tool class must declare ToolSpec")
    spec = contract.model_copy(update={"module": module})
    implementation_is_async = inspect.iscoroutinefunction(tool_type.__call__)
    signature_is_async = spec.signature.startswith("await ")
    # A Tool that submits work with an end is called without await and returns
    # its Handle at once, unless it declares await to give the committed one.
    submits = submits_on_call(spec.return_kind.value, spec.signature)
    expected_await = implementation_is_async and not submits
    if signature_is_async is not expected_await or (
        submits and not implementation_is_async
    ):
        expected_form = "await callable(...)" if expected_await else "callable(...)"
        raise ValueError(
            "validated_tool_class_spec callable syntax mismatch: "
            f"tool={spec.qualified_name!r}, implementation_async="
            f"{implementation_is_async!r}, signature={spec.signature!r}, "
            f"expected_form={expected_form!r}"
        )
    _require_declared_calls_bind(
        location="validated_tool_class_spec",
        label=spec.qualified_name,
        declared_signature=spec.signature,
        implementation=tool_type.__call__,
    )
    admitted = tool_class_spec(tool_type).model_copy(
        update={
            "contract": spec.model_copy(
                update={"secret_parameters": secret_parameter_names(tool_type.__call__)}
            )
        }
    )
    return admitted


def handle_class_spec(handle_type: type) -> PluginHandleClassSpec:
    """Validate and capture one Handle's complete admission-time contract."""
    spec = getattr(handle_type, "contract", None)
    if not isinstance(spec, HandleSpec):
        raise TypeError(
            "handle_class_spec: "
            f"{handle_type.__module__}.{handle_type.__name__} must declare "
            "contract=HandleSpec(...)"
        )
    if spec.handle_type != handle_type.__name__:
        raise ValueError(
            "handle_class_spec: "
            f"{handle_type.__name__} declares handle_type={spec.handle_type!r}"
        )
    validate_handle_attributes(handle_type, spec)
    reader = spec.result_reader()
    if reader is not None and not hasattr(handle_type, reader.name):
        raise TypeError(
            f"handle_class_spec: nothing reads the result of {spec.handle_type}. "
            "Its HandleSpec declares AsyncResultProtocol, so let the class "
            "inherit AsyncResultMixin, or define the method that reads it."
        )
    for method in spec.methods:
        implementation = getattr(handle_type, method.name, None)
        if implementation is None:
            raise ValueError(
                "handle_class_spec: the declared method has "
                f"no implementation; handle={spec.handle_type!r} "
                f"method={method.name!r} signature={method.signature!r}"
            )
        _require_declared_call_form_matches_implementation(
            handle_type=spec.handle_type,
            method_name=method.name,
            declared_signature=method.signature,
            implementation=implementation,
            submits=submits_on_call(method.return_kind.value, method.signature),
        )
        _require_declared_calls_bind(
            location="handle_class_spec",
            label=f"{spec.handle_type}.{method.name}",
            declared_signature=method.signature,
            implementation=implementation,
        )
    registered_spec = spec.registered(
        result_capability=issubclass(handle_type, ResultCapability)
    )
    methods = tuple(
        method.model_copy(
            update={
                "secret_parameters": secret_parameter_names(
                    getattr(handle_type, method.name).__call__
                )
            }
        )
        if isinstance(getattr(handle_type, method.name, None), type)
        else method
        for method in registered_spec.custom_methods
    )
    return PluginHandleClassSpec(
        binding=ClassBindingSpec(
            module=handle_type.__module__, cls=handle_type.__name__
        ),
        contract=registered_spec.model_copy(update={"custom_methods": methods}),
        native_method_signatures=dict(
            require_handle_class(handle_type).native_method_signatures
        ),
        abi_identity=f"{handle_type.__module__}:{handle_type.__qualname__}"
        if handle_type.__module__.startswith("perdura.abi.")
        else None,
    )
