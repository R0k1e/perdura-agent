"""Tool contract binder for owner-scoped Plugin registrations."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, NamedTuple

from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import PluginHandleClassSpec
from perdura.abi.plugin.declarations import (
    tool_class_spec,
)
from perdura.abi.plugin.links import LinkMap
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ClassBindingSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.security import secret_parameter_names
from perdura.abi.tool.availability import AgentRole, CallableAvailability
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.handle import (
    BaseHandle,
    ResultCapability,
    handle_tool_result_name_for_spec,
)
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.registration import validate_handle_attributes
from perdura.abi.tool.specification import (
    HandleSpec,
    ToolResultEmission,
    ToolSpec,
)
from perdura.abi.tool.submitted_handle import submits_on_call
from perdura.primitive.identities import ContextId, PluginName
from perdura.primitive.secret_input import SecretInput

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def _require_module_rooted_prefix(
    spec: HandleSpec, *, declaring_modules: frozenset[str]
) -> None:
    """Reject a handle that names its methods outside the module it lives in.

    A handle may be declared by more than one module so each one's docs reach
    it; it still lives in one of them. Registration is the only place the
    declared path and the declaring modules are both known.
    """

    modules = frozenset(module for module in declaring_modules if module)
    if not modules:
        if "." in spec.visible_prefix:
            raise ValueError(
                "PluginRegistry.validate_contract_references: a top-level handle "
                "names its methods under one root segment; "
                f"handle={spec.handle_type!r} "
                f"visible_prefix={spec.visible_prefix!r}"
            )
        return
    if any(
        spec.visible_prefix == module or spec.visible_prefix.startswith(f"{module}.")
        for module in modules
    ):
        return
    raise ValueError(
        "PluginRegistry.validate_contract_references: a handle names its methods "
        "under a module it is declared by; "
        f"handle={spec.handle_type!r} visible_prefix={spec.visible_prefix!r} "
        f"declaring_modules={sorted(modules)!r}"
    )


def require_handle_class(handle_type: type) -> type[BaseHandle]:
    """Return one registered handle class as its declared ABI base type."""

    if isinstance(handle_type, type) and issubclass(handle_type, BaseHandle):
        return handle_type
    raise TypeError(
        "PluginRegistry.register_handle_class: handle class must derive from the "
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

    A method that submits work with an end is called without ``await`` and
    returns its Handle at once, so it is declared ``def`` over an
    asynchronous implementation.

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
            "PluginRegistry.register_handle_class callable syntax mismatch: "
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


def _handle_visible_names(self: PluginRegistry, spec: HandleSpec) -> set[str]:
    return {
        handle_tool_result_name_for_spec(spec, method.name) for method in spec.methods
    }


def register_tool_module(
    self: PluginRegistry,
    module_name: str,
    *,
    tools: tuple[type[Tool], ...],
    handles: tuple[type, ...] = (),
    owner: str = "",
) -> None:
    for handle_type in handles:
        self.register_handle_class(
            handle_type, owner=owner, declaring_module=module_name
        )
    for tool_type in tools:
        self.register_tool(tool_type, module=module_name, owner=owner)


def register_top_level_tools(
    self: PluginRegistry,
    *,
    tools: tuple[type[Tool], ...],
    handles: tuple[type, ...] = (),
    owner: str = "",
) -> None:
    for handle_type in handles:
        self.register_handle_class(handle_type, owner=owner)
    for tool_type in tools:
        self.register_tool(tool_type, module="", owner=owner)


def validate_contract_references(self: PluginRegistry) -> None:
    """Validate all cross-handle references after all plugins are loaded."""
    self._validate_contract_registry()


def register_handle_class(
    self: PluginRegistry,
    handle_type: type,
    *,
    owner: str = "",
    declaring_module: str = "",
) -> None:
    self.register_handle_spec(
        handle_class_spec(handle_type),
        owner=owner,
        declaring_module=declaring_module,
    )
    self.handle_classes.register_class(require_handle_class(handle_type))


def _register_tool_spec_if_missing(
    self: PluginRegistry,
    spec: ToolSpec,
    *,
    owner: str = "",
) -> bool:
    try:
        existing = self.contract_registry.get_tool(spec.qualified_name)
    except KeyError:
        self.contract_registry.register_tool(spec, owner=owner)
        return True
    if existing == spec:
        return False
    raise ValueError(
        "PluginRegistry.register_tool conflicting contract; "
        f"qualified_name={spec.qualified_name!r}"
    )


def _register_handle_spec_if_missing(
    self: PluginRegistry,
    spec: HandleSpec,
    *,
    owner: str = "",
) -> bool:
    try:
        existing = self.contract_registry.get_handle(spec.handle_type)
    except KeyError:
        self.contract_registry.register_handle(spec, owner=owner)
        return True
    if existing == spec:
        return False
    raise ValueError(
        "PluginRegistry.register_handle_class conflicting contract; "
        f"handle_type={spec.handle_type!r}"
    )


def register_tool(
    self: PluginRegistry, tool_type: type[Tool], *, module: str, owner: str = ""
) -> None:
    self.register_tool_spec(
        validated_tool_class_spec(tool_type, module=module),
        module=module,
        owner=owner,
    )


def register_module_handle_factory(
    self: PluginRegistry,
    module_name: str,
    factory: CallableBindingSpec,
    *,
    owner: str = "",
) -> None:
    if not module_name:
        raise ValueError(
            "PluginRegistry.register_module_handle_factory: module_name must be non-empty"
        )
    existing = self._module_handle_factories.get(module_name)
    if existing is not None and existing != factory:
        raise ValueError(
            "PluginRegistry.register_module_handle_factory: duplicate factory "
            f"module={module_name!r}"
        )
    if existing is None:
        self._module_handle_factory_count += 1
    self._module_handle_factories[module_name] = factory
    if owner:
        self._module_handle_factory_owners[module_name] = owner


def list_registered_tool_result_source_names(self: PluginRegistry) -> tuple[str, ...]:
    owners = {
        *self._tool_class_owners.values(),
        *self._handle_class_owners.values(),
    }
    tool_names: set[str] = set()
    for owner in owners:
        tool_names.update(self._registered_callable_leaf_names_for_owner(owner))
    return tuple(sorted(tool_names))


def resolve_callable_owner(
    self: PluginRegistry, callable_name: str
) -> PluginName | None:
    """Resolve one registered visible callable to its unique Plugin owner."""

    normalized = callable_name.strip()
    if not normalized:
        raise ValueError("PluginRegistry.resolve_callable_owner requires a name")
    owners = {
        *self._tool_class_owners.values(),
        *self._handle_class_owners.values(),
    }
    matches = tuple(
        sorted(
            owner
            for owner in owners
            if normalized in self._registered_callable_leaf_names_for_owner(owner)
        )
    )
    if len(matches) > 1:
        raise ValueError(
            "PluginRegistry.resolve_callable_owner found duplicate authority; "
            f"callable_name={normalized!r} owners={matches!r}"
        )
    if not matches:
        return None
    return self._tool_result_source_names_by_owner.get(
        matches[0], PluginName(matches[0])
    )


def resolve_visible_tool_result_owner(
    self: PluginRegistry, callable_name: str
) -> PluginName | None:
    """Resolve the owner that emits this callable's visible tool_result fact.

    Returns the callable's owner (as ``resolve_callable_owner``) unless the
    callable declares ``result_emission = SUPPRESS``, in which case it emits no
    visible ``plugin.<owner>.tool_result`` and this returns ``None``. This is
    the single authority the recorded syscall dispatcher consults to decide
    whether a syscall terminal produces a visible tool_result message.
    """

    owner = self.resolve_callable_owner(callable_name)
    if owner is None:
        return None
    normalized = callable_name.strip()
    for spec in self.iter_tool_specs():
        qualified = f"{spec.module}.{spec.name}" if spec.module else spec.name
        if (
            qualified == normalized
            and spec.result_emission is ToolResultEmission.SUPPRESS
        ):
            return None
    return owner


def resolve_callable_result_authority(
    self: PluginRegistry, callable_name: str
) -> MessageAuthority:
    """The result authority one registered visible callable declares.

    A tool answers with its ``ToolSpec``; a Handle method with its
    ``HandleMethodSpec``, named as its tool-result name. A name no
    registered callable carries raised its syscall as the runtime's own
    step, so it states ``RUNTIME``.
    """

    normalized = callable_name.strip()
    for spec in self.iter_tool_specs():
        if spec.qualified_name == normalized:
            return spec.result_authority
    for handle_spec in self._iter_handle_specs():
        for method in handle_spec.methods:
            if handle_tool_result_name_for_spec(handle_spec, method.name) == normalized:
                return method.result_authority
    return MessageAuthority.RUNTIME


@dataclass(frozen=True)
class CallableDocumentation:
    """Where man() documents one visible callable, and the signature it states."""

    doc_name: str
    signature: str


def resolve_callable_documentation(
    self: PluginRegistry, callable_name: str
) -> CallableDocumentation | None:
    """The name man() documents one visible callable under, and its signature.

    A tool answers with its ``ToolSpec``; a Handle method, named as its
    tool-result name, with its ``HandleMethodSpec`` under
    ``<HandleType>.<method>``. A name no registered callable carries has none.
    """

    normalized = callable_name.strip()
    for spec in self.iter_tool_specs():
        if spec.qualified_name == normalized:
            return CallableDocumentation(spec.qualified_name, spec.signature)
    for handle_spec in self._iter_handle_specs():
        for method in handle_spec.methods:
            if handle_tool_result_name_for_spec(handle_spec, method.name) == normalized:
                return CallableDocumentation(
                    f"{handle_spec.handle_type}.{method.name}", method.signature
                )
    return None


def resolve_syscall_secret_parameters(
    self: PluginRegistry, syscall_name: str
) -> tuple[str, ...]:
    """Read parameter types from the callables that declare this syscall."""
    names: set[str] = set()
    for spec in self.iter_tool_specs():
        if spec.execution is not None and syscall_name in spec.execution.kernel_ops:
            names.update(spec.secret_parameters)
            names.update(
                item.path for item in spec.secret_inputs if item.plaintext_is_secret
            )
    for handle in self._iter_handle_specs():
        for method in handle.methods:
            if syscall_name in method.kernel_ops:
                names.update(method.secret_parameters)
                names.update(
                    item.path
                    for item in method.secret_inputs
                    if item.plaintext_is_secret
                )
    return tuple(sorted(names))


def resolve_tool_secret_inputs(
    self: PluginRegistry, tool_name: str
) -> tuple[SecretInput, ...]:
    """The secret inputs the named call declares, none if it declares none.

    A call is named by its Tool's qualified name or, for a Handle method, by the
    kernel operation it issues; the operation's declarations are the union of
    the callables that issue it.
    """
    for spec in self.iter_tool_specs():
        if spec.qualified_name == tool_name:
            return spec.secret_inputs
    for handle in self._iter_handle_specs():
        for method in handle.methods:
            if handle_tool_result_name_for_spec(handle, method.name) == tool_name:
                return method.secret_inputs
    declared: dict[SecretInput, None] = {}
    for spec in self.iter_tool_specs():
        if spec.execution is not None and tool_name in spec.execution.kernel_ops:
            declared.update(dict.fromkeys(spec.secret_inputs))
    for handle in self._iter_handle_specs():
        for method in handle.methods:
            if tool_name in method.kernel_ops:
                declared.update(dict.fromkeys(method.secret_inputs))
    return tuple(declared)


def iter_tool_specs(self: PluginRegistry) -> tuple[ToolSpec, ...]:
    """Project the admitted metadata for every registered Tool."""
    return tuple(
        declaration.contract.model_copy(
            update={
                "module": module,
                "owner": self._owner_for_tool_class(declaration),
            }
        )
        for module, declarations in (
            *self._module_tool_classes.items(),
            ("", self._top_level_tool_classes),
        )
        for declaration in declarations
    )


def _owner_for_tool_class(self: PluginRegistry, declaration: ToolClassSpec) -> str:
    return self._tool_class_owners.get(self._tool_class_key(declaration), "")


def _owner_for_handle_class(
    self: PluginRegistry, declaration: PluginHandleClassSpec
) -> str:
    return self._handle_class_owners.get(self._tool_class_key(declaration), "")


def visible_tool_specs(
    self: PluginRegistry, *, excluded_plugins: frozenset[str] = frozenset()
) -> tuple[ToolSpec, ...]:
    """Single owner-filtered tool view shared by link projection and docs.

    A tool is hidden when its owning plugin is in ``excluded_plugins``
    (scoped- or globally-disabled). Owner-less platform builtins are always
    visible. This is the authoritative tool-visibility source — both the
    sandbox link map and the tool docs snapshot derive from it.
    """
    return tuple(
        spec
        for spec in self.iter_tool_specs()
        if not (spec.owner and spec.owner in excluded_plugins)
    )


def _iter_handle_specs(
    self: PluginRegistry, *, excluded_plugins: frozenset[str] = frozenset()
) -> tuple[HandleSpec, ...]:
    return tuple(
        declaration.contract
        for declaration in self._handle_classes
        if any(
            declaration.contract.handle_type in declarations
            for owner, declarations in self._handle_declarations_by_owner.items()
            if owner not in excluded_plugins
        )
    )


def list_handle_specs(self: PluginRegistry) -> tuple[HandleSpec, ...]:
    return self._iter_handle_specs()


def _validate_contract_registry(self: PluginRegistry) -> None:
    self.contract_registry.validate_references()
    for kind in {
        spec.native_identity_kind
        for spec in self.list_handle_specs()
        if spec.native_identity_kind is not None
    }:
        self.resolve_native_handle_spec(kind)
    for handle_class in self._handle_classes:
        spec = handle_class.contract
        if not isinstance(spec, HandleSpec):
            continue
        _require_module_rooted_prefix(
            spec,
            declaring_modules=frozenset(
                self._handle_declaring_modules.get(spec.handle_type, {""})
            ),
        )


def build_module_specs_for(
    self: PluginRegistry,
    link_map: LinkMap,
) -> list[BuiltinModuleSpec]:
    """Build BuiltinModuleSpec list restricted to the link-map's visible tools."""
    specs: list[BuiltinModuleSpec] = []
    for module_name, tool_classes in self._module_tool_classes.items():
        if module_name not in link_map.visible_modules:
            continue
        visible_classes = [
            tool_class
            for tool_class in tool_classes
            if f"{module_name}.{tool_class.contract.name}"
            in link_map.visible_tool_qualified_names
        ]
        if not visible_classes:
            continue
        specs.append(
            BuiltinModuleSpec(
                module_name=module_name,
                description="",
                tools=tuple(tool_class for tool_class in visible_classes),
                module_handle_factory=self._module_handle_factories.get(module_name),
            )
        )
    specs.append(self.build_handle_class_module_spec())
    return specs


def build_top_level_tool_specs_for(
    self: PluginRegistry,
    link_map: LinkMap,
) -> list[dict[str, object]]:
    """Build top-level tool spec list restricted to the link-map's visible tools."""
    specs: list[dict[str, object]] = []
    for tool_class in self._top_level_tool_classes:
        name = tool_class.contract.name
        if name not in link_map.visible_top_level_tools:
            continue
        specs.append(tool_class.model_dump(mode="json"))
    return specs


def build_module_specs(
    self: PluginRegistry,
    enabled_modules: set[str] | None = None,
    disabled_modules: set[str] | None = None,
) -> list[BuiltinModuleSpec]:
    specs: list[BuiltinModuleSpec] = []
    for module_name, tool_classes in self._module_tool_classes.items():
        if enabled_modules is not None and module_name not in enabled_modules:
            continue
        if disabled_modules is not None and module_name in disabled_modules:
            continue
        specs.append(
            BuiltinModuleSpec(
                module_name=module_name,
                description="",
                tools=tuple(tool_class for tool_class in tool_classes),
                module_handle_factory=self._module_handle_factories.get(module_name),
            )
        )
    specs.append(self.build_handle_class_module_spec())
    return specs


def build_handle_class_module_spec(self: PluginRegistry) -> BuiltinModuleSpec:
    """Declare every registered handle class for sandbox-side resolution.

    The spec carries no module name and no tools, so it injects nothing into
    the agent namespace; it exists only so the sandbox handle registry is
    declared rather than inferred from import order.
    """

    return BuiltinModuleSpec(
        module_name="",
        handles=tuple(self._handle_classes),
    )


def build_top_level_tool_specs(
    self: PluginRegistry,
    enabled_tools: set[str] | None = None,
    disabled_tools: set[str] | None = None,
) -> list[dict[str, object]]:
    specs: list[dict[str, object]] = []
    for tool_class in self._top_level_tool_classes:
        name = tool_class.contract.name
        if enabled_tools is not None and name not in enabled_tools:
            continue
        if disabled_tools is not None and name in disabled_tools:
            continue
        specs.append(tool_class.model_dump(mode="json"))
    return specs


def list_plugin_tools_for_owner(
    self: PluginRegistry, owner: str
) -> tuple[ToolSpec, ...]:
    return self.contract_registry.tools_for_owner(owner)


def list_plugin_handles_for_owner(
    self: PluginRegistry, owner: str
) -> tuple[HandleSpec, ...]:
    return self.contract_registry.handles_for_owner(owner)


def _unregister_tool_classes(self: PluginRegistry, owner: str) -> None:
    owned_classes = {
        key
        for key, stored_owner in self._tool_class_owners.items()
        if stored_owner == owner
    }
    if owned_classes:
        for module_name, tool_classes in tuple(self._module_tool_classes.items()):
            remaining = [
                tool_class
                for tool_class in tool_classes
                if self._tool_class_key(tool_class) not in owned_classes
            ]
            if remaining:
                self._module_tool_classes[module_name] = remaining
                continue
            self._module_tool_classes.pop(module_name, None)
        self._top_level_tool_classes = [
            tool_class
            for tool_class in self._top_level_tool_classes
            if self._tool_class_key(tool_class) not in owned_classes
        ]
        for key in owned_classes:
            self._tool_class_owners.pop(key, None)
    removed = self._handle_declarations_by_owner.pop(owner, {})
    for handle_type in removed:
        surviving = [
            (remaining_owner, declarations[handle_type])
            for remaining_owner, declarations in self._handle_declarations_by_owner.items()
            if handle_type in declarations
        ]
        current = next(
            declaration
            for declaration in self._handle_classes
            if declaration.contract.handle_type == handle_type
        )
        current_key = self._tool_class_key(current)
        if not surviving:
            self._handle_classes.remove(current)
            self._handle_class_owners.pop(current_key, None)
            self._handle_declaring_modules.pop(handle_type, None)
            self.handle_classes.unregister(handle_type)
            continue
        self._handle_declaring_modules[handle_type] = set().union(
            *(contribution.declaring_modules for _, contribution in surviving)
        )
        if self._owner_for_handle_class(current) != owner:
            continue
        remaining_owner, contribution = surviving[0]
        replacement = contribution.declaration
        self._handle_classes[self._handle_classes.index(current)] = replacement
        self._handle_class_owners.pop(current_key, None)
        if remaining_owner:
            self._handle_class_owners[self._tool_class_key(replacement)] = (
                remaining_owner
            )
        self.handle_classes.unregister(handle_type)
        self.handle_classes.declare(
            replacement.binding,
            replacement.contract,
            abi_identity=replacement.abi_identity,
        )
        self.contract_registry.register_handle(
            replacement.contract, owner=remaining_owner
        )


def _tool_class_key(
    declaration: ToolClassSpec | PluginHandleClassSpec,
) -> tuple[str, str, str]:
    binding = (
        declaration if isinstance(declaration, ToolClassSpec) else declaration.binding
    )
    package = binding.package
    return (
        str(package.content_digest) if package is not None else "",
        binding.module,
        binding.cls,
    )


def _append_tool_class(
    classes: list[ToolClassSpec], declaration: ToolClassSpec
) -> None:
    key = _tool_class_key(declaration)
    if any(_tool_class_key(existing) == key for existing in classes):
        return
    classes.append(declaration)


def _append_handle_class(
    classes: list[PluginHandleClassSpec], declaration: PluginHandleClassSpec
) -> None:
    key = _tool_class_key(declaration)
    if any(
        _tool_class_key(existing) == key
        or (
            declaration.abi_identity is not None
            and existing.abi_identity == declaration.abi_identity
            and existing.contract == declaration.contract
        )
        for existing in classes
    ):
        return
    classes.append(declaration)


def discover_modules(self: PluginRegistry) -> dict[str, list[ToolClassSpec]]:
    return {
        module: list(declarations)
        for module, declarations in self._module_tool_classes.items()
    }


def discover_top_level_tools(self: PluginRegistry) -> list[ToolClassSpec]:
    return list(self._top_level_tool_classes)


def iter_handle_classes(self: PluginRegistry) -> list[PluginHandleClassSpec]:
    return list(self._handle_classes)


def get_handle_class(self: PluginRegistry, handle_type: str) -> type[BaseHandle]:
    return self.handle_classes.resolve(handle_type)


def _registered_callable_leaf_names_for_owner(
    self: PluginRegistry, owner: str
) -> set[str]:
    return {spec.qualified_name for spec in self.list_plugin_tools_for_owner(owner)} | {
        name
        for spec in self.list_plugin_handles_for_owner(owner)
        for name in self._handle_visible_names(spec)
    }


def validated_tool_class_spec(tool_type: type[Tool], *, module: str) -> ToolClassSpec:
    """Validate a Tool implementation against every call its contract promises."""
    contract = getattr(tool_type, "contract", None)
    if not isinstance(contract, ToolSpec):
        raise TypeError("An admitted Tool class must declare ToolSpec")
    spec = contract.model_copy(update={"module": module})
    implementation_is_async = inspect.iscoroutinefunction(tool_type.__call__)
    signature_is_async = spec.signature.startswith("await ")
    # A Tool that submits work with an end is called without await and
    # returns its Handle at once.
    submits = submits_on_call(spec.return_kind.value)
    expected_await = implementation_is_async and not submits
    if signature_is_async is not expected_await or (
        submits and not implementation_is_async
    ):
        expected_form = "await callable(...)" if expected_await else "callable(...)"
        raise ValueError(
            "PluginRegistry.register_tool callable syntax mismatch: "
            f"tool={spec.qualified_name!r}, implementation_async="
            f"{implementation_is_async!r}, signature={spec.signature!r}, "
            f"expected_form={expected_form!r}"
        )
    _require_declared_calls_bind(
        location="PluginRegistry.register_tool",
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
            "PluginRegistry.register_handle_class: "
            f"{handle_type.__module__}.{handle_type.__name__} must declare "
            "contract=HandleSpec(...)"
        )
    if spec.handle_type != handle_type.__name__:
        raise ValueError(
            "PluginRegistry.register_handle_class: "
            f"{handle_type.__name__} declares handle_type={spec.handle_type!r}"
        )
    validate_handle_attributes(handle_type, spec)
    for method in spec.methods:
        implementation = getattr(handle_type, method.name, None)
        if implementation is None:
            raise ValueError(
                "PluginRegistry.register_handle_class: the declared method has "
                f"no implementation; handle={spec.handle_type!r} "
                f"method={method.name!r} signature={method.signature!r}"
            )
        _require_declared_call_form_matches_implementation(
            handle_type=spec.handle_type,
            method_name=method.name,
            declared_signature=method.signature,
            implementation=implementation,
            submits=submits_on_call(method.return_kind.value),
        )
        _require_declared_calls_bind(
            location="PluginRegistry.register_handle_class",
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


@dataclass
class _OwnedHandleDeclaration:
    declaration: PluginHandleClassSpec
    declaring_modules: set[str] = field(default_factory=set)


def register_handle_spec(
    self: PluginRegistry,
    declaration: PluginHandleClassSpec,
    *,
    owner: str = "",
    declaring_module: str = "",
) -> None:
    """Install an admitted Handle contract without resolving its class."""
    spec = declaration.contract
    self.handle_classes.declare(
        declaration.binding,
        declaration.contract,
        abi_identity=declaration.abi_identity,
    )
    registered = self._register_handle_spec_if_missing(spec, owner=owner)
    owned = self._handle_declarations_by_owner.setdefault(owner, {}).setdefault(
        spec.handle_type, _OwnedHandleDeclaration(declaration)
    )
    owned.declaring_modules.add(declaring_module)
    self._handle_declaring_modules.setdefault(spec.handle_type, set()).add(
        declaring_module
    )
    self._append_handle_class(self._handle_classes, declaration)
    if registered:
        self._handle_spec_count += 1
        if owner:
            self._handle_class_owners[self._tool_class_key(declaration)] = owner


def register_tool_spec(
    self: PluginRegistry, declaration: ToolClassSpec, *, module: str, owner: str = ""
) -> None:
    """Install an admitted Tool contract without resolving its implementation."""
    spec = declaration.contract.model_copy(update={"module": module})
    registered = self._register_tool_spec_if_missing(spec, owner=owner)
    if module:
        self._append_tool_class(
            self._module_tool_classes.setdefault(module, []), declaration
        )
    else:
        self._append_tool_class(self._top_level_tool_classes, declaration)
    if registered:
        self._tool_spec_count += 1
        if owner:
            self._tool_class_owners[self._tool_class_key(declaration)] = owner


class _NativeContextTarget(StrEnum):
    UNSCOPED = "unscoped"
    CALLER = "caller"
    RECEIVER = "receiver"


@dataclass(frozen=True)
class RegisteredCallableAvailability:
    """Structural availability plus its actual registered scope binding."""

    availability: CallableAvailability
    target_mode: _NativeContextTarget

    def allows(
        self, role: AgentRole, *, caller: ContextId, arguments: JsonObject
    ) -> bool:
        target = None
        if self.target_mode is not _NativeContextTarget.UNSCOPED:
            if "context_id" in arguments:
                requested = arguments["context_id"]
                if not isinstance(requested, str) or not requested.strip():
                    return False
                target = ContextId(requested)
            elif self.target_mode is _NativeContextTarget.RECEIVER:
                return False
            else:
                target = caller
        return self.availability.allows(role, caller=caller, target=target)


def _registered_availability(
    availability: CallableAvailability, target_mode: _NativeContextTarget
) -> RegisteredCallableAvailability:
    return RegisteredCallableAvailability(
        availability=availability,
        target_mode=target_mode
        if availability.own_context
        else _NativeContextTarget.UNSCOPED,
    )


def resolve_syscall_availability(
    self: PluginRegistry, syscall_name: str, *, provider_owner: str | None = None
) -> RegisteredCallableAvailability | None:
    """Derive one structural condition from the actual registered callables.

    Public names supplied by callers do not participate. Multiple wrappers
    for one native operation must declare the same effective condition.
    """
    candidates = syscall_availabilities(
        self, syscall_name, provider_owner=provider_owner
    )
    if not candidates:
        return None
    condition = candidates[0]
    if any(candidate != condition for candidate in candidates[1:]):
        raise ValueError(
            "Registered callables disagree on native operation availability; "
            f"operation={syscall_name!r}"
        )
    return condition


def syscall_availabilities(
    self: PluginRegistry, syscall_name: str, *, provider_owner: str | None = None
) -> tuple[RegisteredCallableAvailability, ...]:
    """The condition of each registered callable that performs one operation.

    A Plugin's Handle may perform another Plugin's operation, as a browser
    screenshot shows its file: each callable keeps its own condition.
    """
    candidates: list[RegisteredCallableAvailability] = []
    for spec in self.iter_tool_specs():
        if provider_owner is not None and spec.owner != provider_owner:
            continue
        if spec.execution is not None and syscall_name in spec.execution.kernel_ops:
            candidates.append(
                _registered_availability(spec.availability, _NativeContextTarget.CALLER)
            )
    handles = (
        self.list_handle_specs()
        if provider_owner is None
        else self.list_plugin_handles_for_owner(provider_owner)
    )
    for handle in handles:
        for method in handle.methods:
            if syscall_name not in method.kernel_ops:
                continue
            candidates.append(
                _registered_availability(
                    CallableAvailability(
                        roles=tuple(
                            role
                            for role in AgentRole
                            if role in handle.availability.roles
                            and role in method.availability.roles
                        ),
                        own_context=handle.availability.own_context
                        or method.availability.own_context,
                    ),
                    _NativeContextTarget.RECEIVER,
                )
            )
    return tuple(candidates)


def resolve_native_handle_spec(
    self: PluginRegistry, kind: HandleIdentityKind
) -> HandleSpec:
    matches = tuple(
        spec for spec in self.list_handle_specs() if spec.native_identity_kind is kind
    )
    if not matches:
        raise LookupError(
            f"No registered Handle declares native identity kind {kind.value!r}"
        )
    if any(spec != matches[0] for spec in matches[1:]):
        raise ValueError(
            f"Registered Handles disagree on native identity kind {kind.value!r}"
        )
    return matches[0]


def resolve_produced_handle_spec(self: PluginRegistry, syscall_name: str) -> HandleSpec:
    """Resolve the native Handle actually declared by one producing call."""
    produced = {
        spec.handle_type
        for spec in self.iter_tool_specs()
        if spec.execution is not None
        and syscall_name in spec.execution.kernel_ops
        and spec.handle_type
    }
    produced.update(
        method.return_handle_type
        for handle in self.list_handle_specs()
        for method in handle.methods
        if syscall_name in method.kernel_ops and method.return_handle_type
    )
    matches = tuple(
        spec
        for spec in self.list_handle_specs()
        if spec.handle_type in produced and spec.native_identity_kind is not None
    )
    if len(produced) != 1 or len(matches) != 1:
        raise ValueError(
            "Native Handle producer requires one exact registered contract; "
            f"operation={syscall_name!r} handles={sorted(produced)!r}"
        )
    return matches[0]
