"""The admitted tool surfaces one Host registry holds, and the facts read from them.

A surface is stored as its package declared it, under the owner that
registered it. Every callable, Handle, module page and passage below is read
from those surfaces, so releasing an owner removes one entry.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cached_property

from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.declarations import PluginModuleDocsDeclaration
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    PluginHandleClassSpec,
    ToolClassSpec,
)
from perdura.abi.tool.availability import AgentRole, CallableAvailability
from perdura.abi.tool.documentation_snapshot import AbsentModule, ToolDocsSnapshot
from perdura.abi.tool.handle import handle_tool_result_name_for_spec
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.registration import ContractRegistry
from perdura.abi.tool.released_call import ReleasedCall, released_result_read
from perdura.abi.tool.specification import (
    HandleMethodSpec,
    HandleSpec,
    ModuleTier,
    ToolSpec,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.primitive.identities import ContextId, PluginName
from perdura.primitive.secret_input import SecretInput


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


@dataclass(frozen=True)
class CallableDocumentation:
    """Where man() documents one visible callable, and the signature it states."""

    doc_name: str
    signature: str


@dataclass(frozen=True)
class _Tool:
    owner: str
    declaration: ToolClassSpec
    spec: ToolSpec


@dataclass(frozen=True)
class _Handle:
    owner: str
    declaration: PluginHandleClassSpec
    owners: frozenset[str]
    modules: frozenset[str]


@dataclass(frozen=True)
class _Callable:
    """One Tool, or one Handle method with the Handle that carries it."""

    name: str
    owner: str
    contract: ToolSpec | HandleMethodSpec
    receiver: HandleSpec | None = None

    @property
    def kernel_ops(self) -> Collection[str]:
        contract = self.contract
        if isinstance(contract, HandleMethodSpec):
            return contract.kernel_ops
        return () if contract.execution is None else contract.execution.kernel_ops

    @property
    def released_as(self) -> tuple[ReleasedCall, ...]:
        if isinstance(self.contract, ToolSpec):
            return self.contract.released_as
        receiver = self.receiver
        return (
            () if receiver is None else receiver.released_as.get(self.contract.name, ())
        )

    def availability(self) -> RegisteredCallableAvailability:
        condition = self.contract.availability
        target = _NativeContextTarget.CALLER
        receiver = self.receiver
        if receiver is not None:
            target = _NativeContextTarget.RECEIVER
            condition = CallableAvailability(
                roles=tuple(
                    role
                    for role in AgentRole
                    if role in receiver.availability.roles and role in condition.roles
                ),
                own_context=receiver.availability.own_context or condition.own_context,
            )
        return RegisteredCallableAvailability(
            availability=condition,
            target_mode=target
            if condition.own_context
            else _NativeContextTarget.UNSCOPED,
        )


def _in_module(module: str, name: str) -> bool:
    return name == module or name.startswith(f"{module}.")


def _require_module_rooted_prefix(
    spec: HandleSpec, declaring_modules: Collection[str]
) -> None:
    """Reject a Handle that names its methods outside the module it lives in.

    A Handle may be declared by more than one module so each one's docs reach
    it; it still lives in one of them.
    """

    modules = sorted(module for module in declaring_modules if module)
    if not modules:
        if "." in spec.visible_prefix:
            raise ValueError(
                "A top-level handle names its methods under one root segment; "
                f"handle={spec.handle_type!r} visible_prefix={spec.visible_prefix!r}"
            )
        return
    if not any(_in_module(module, spec.visible_prefix) for module in modules):
        raise ValueError(
            "A handle names its methods under a module it is declared by; "
            f"handle={spec.handle_type!r} visible_prefix={spec.visible_prefix!r} "
            f"declaring_modules={modules!r}"
        )


def _require_module_docs(declaration: PluginModuleDocsDeclaration) -> None:
    """A module page names its direct dotted parent, and a root its tier."""

    module, parent = declaration.module_name, declaration.parent_module_name
    if not module:
        raise ValueError("Module docs need a module name")
    expected = module.rpartition(".")[0]
    if expected and not parent:
        raise ValueError(
            "Dotted child modules require an explicit direct parent; "
            f"module={module!r} expected_parent={expected!r}"
        )
    if parent != expected:
        raise ValueError(
            "A module's parent must be its direct dotted parent; "
            f"module={module!r} parent={parent!r} expected_parent={expected!r}"
        )
    if declaration.tier is None and not parent:
        raise ValueError(
            f"A root module declares its tier; module={module!r} "
            f"expected one of {[member.value for member in ModuleTier]!r}"
        )


@dataclass
class _Catalog:
    """Everything the held surfaces declare, by the name a reader asks for.

    One that a reader can find changes no more, so what is derived from it here
    is derived once, by whichever thread asks first.
    """

    tools: dict[str, _Tool] = field(default_factory=dict)
    handles: dict[str, _Handle] = field(default_factory=dict)
    module_docs: dict[str, PluginModuleDocsDeclaration] = field(default_factory=dict)

    def add(self, owner: str, surface: PluginToolSurfaceDocument) -> None:
        """Index one surface; the first owner of an equal contract keeps it."""

        module = surface.module
        for declaration in surface.handles:
            name = declaration.contract.handle_type
            held = self.handles.setdefault(
                name, _Handle(owner, declaration, frozenset(), frozenset())
            )
            self.handles[name] = replace(
                held, owners=held.owners | {owner}, modules=held.modules | {module}
            )
        for declaration in surface.tools:
            spec = declaration.contract.model_copy(
                update={"module": module, "owner": ""}
            )
            held = self.tools.setdefault(
                spec.qualified_name, _Tool(owner, declaration, spec)
            )
            if held.spec != spec:
                raise ValueError(
                    "Two Plugins declare one tool with conflicting contracts; "
                    f"qualified_name={spec.qualified_name!r} "
                    f"owners={[held.owner, owner]!r}"
                )
        for page in surface.module_docs:
            _require_module_docs(page)
            if self.module_docs.setdefault(page.module_name, page) != page:
                raise ValueError(
                    "Two surfaces declare conflicting docs for one module; "
                    f"module={page.module_name!r} owner={owner!r}"
                )

    def with_surface(self, owner: str, surface: PluginToolSurfaceDocument) -> _Catalog:
        """This catalog and one more surface; a refused one changes nothing."""

        catalog = _Catalog(dict(self.tools), dict(self.handles), dict(self.module_docs))
        catalog.add(owner, surface)
        return catalog

    @cached_property
    def ordered_tools(self) -> tuple[_Tool, ...]:
        """Module tools by module, in registration order, then top-level tools."""

        modules = list(dict.fromkeys(tool.spec.module for tool in self.tools.values()))
        return tuple(
            sorted(
                self.tools.values(),
                key=lambda tool: (
                    not tool.spec.module,
                    modules.index(tool.spec.module),
                ),
            )
        )

    def _callables(self) -> Iterator[_Callable]:
        for tool in self.ordered_tools:
            yield _Callable(tool.spec.qualified_name, tool.owner, tool.spec)
        for handle in self.handles.values():
            spec = handle.declaration.contract
            for method in spec.methods:
                yield _Callable(
                    handle_tool_result_name_for_spec(spec, method.name),
                    handle.owner,
                    method,
                    spec,
                )

    @cached_property
    def callables(self) -> Mapping[str, _Callable]:
        """The first callable of each name."""

        named: dict[str, _Callable] = {}
        for item in self._callables():
            named.setdefault(item.name, item)
        return named

    @cached_property
    def performers(self) -> Mapping[str, tuple[_Callable, ...]]:
        """The callables that may ask the kernel for each operation."""

        found: dict[str, tuple[_Callable, ...]] = {}
        for item in self._callables():
            for operation in dict.fromkeys(item.kernel_ops):
                found[operation] = (*found.get(operation, ()), item)
        return found


@dataclass(kw_only=True)
class ToolSurfaceRegistry:
    """The tool surfaces of every registered owner."""

    # The tool modules this run does not declare, resolved once at the
    # composition root from what the Host can run. A withdrawn module
    # reaches no registration, and every passage that teaches it is dropped
    # from the docs snapshot.
    withdrawn_tool_modules: frozenset[str] = field(default_factory=frozenset)
    # Withdrawn modules a person can provide; the docs snapshot states each as
    # an unavailable module with its reason, and no callable is declared.
    absent_tool_modules: Mapping[str, AbsentModule] = field(default_factory=dict)
    handle_classes: HandleClassRegistry = field(default_factory=HandleClassRegistry)
    _tool_surfaces: dict[str, list[PluginToolSurfaceDocument]] = field(
        default_factory=dict
    )
    _catalog: _Catalog = field(default_factory=_Catalog)
    _tool_result_source_names_by_owner: dict[str, PluginName] = field(
        default_factory=dict
    )
    # The documentation built from the held surfaces, by what selected it.
    _tool_docs: dict[Hashable, ToolDocsSnapshot] = field(default_factory=dict)

    def tool_docs(
        self, selection: Hashable, build: Callable[[], ToolDocsSnapshot]
    ) -> ToolDocsSnapshot:
        """The documentation of one selection, built once per held surfaces."""

        # A change of the surfaces installs a new store, so a build that read
        # the old surfaces on another thread cannot answer for the new ones.
        held = self._tool_docs
        docs = held.get(selection)
        return held.setdefault(selection, build()) if docs is None else docs

    def register_tool_surface(
        self, surface: PluginToolSurfaceDocument, *, owner: str = ""
    ) -> None:
        """Hold one admitted surface; a conflict with another one is refused.

        The first owner of an equal contract keeps it. Nobody finds a refused
        surface; releasing its owner forgets it.
        """

        self._tool_surfaces.setdefault(owner, []).append(surface)
        self._declare_handles(surface)
        # Another thread may read the registry; it sees the old or the new one.
        self._catalog = self._catalog.with_surface(owner, surface)
        self._tool_docs = {}

    def _declare_handles(self, surface: PluginToolSurfaceDocument) -> None:
        for declaration in surface.handles:
            self.handle_classes.declare(
                declaration.binding,
                declaration.contract,
                abi_identity=declaration.abi_identity,
            )

    def release_tool_surfaces(self, owner: str) -> None:
        """Forget everything one owner declared; another owner's equal copy stays."""

        self._tool_result_source_names_by_owner.pop(owner, None)
        released = self._tool_surfaces.pop(owner, None)
        if released is None:
            return
        for surface in released:
            for declaration in surface.handles:
                self.handle_classes.unregister(declaration.contract.handle_type)
        catalog = _Catalog()
        for remaining, surface in self.tool_surfaces():
            self._declare_handles(surface)
            catalog.add(remaining, surface)
        self._catalog = catalog
        self._tool_docs = {}

    def tool_surfaces(
        self, *, excluded_plugins: frozenset[str] = frozenset()
    ) -> Iterator[tuple[str, PluginToolSurfaceDocument]]:
        for owner, surfaces in self._tool_surfaces.items():
            if owner not in excluded_plugins:
                yield from ((owner, surface) for surface in surfaces)

    def validate_contract_references(self) -> None:
        """Validate every cross-Handle reference after all Plugins are loaded."""

        contracts = ContractRegistry()
        for tool in self._catalog.tools.values():
            contracts.register_tool(tool.spec)
        for handle in self._catalog.handles.values():
            contracts.register_handle(handle.declaration.contract)
        contracts.validate_references()
        for spec in self.list_handle_specs():
            if spec.native_identity_kind is not None:
                self.resolve_native_handle_spec(spec.native_identity_kind)
        for handle in self._catalog.handles.values():
            _require_module_rooted_prefix(handle.declaration.contract, handle.modules)

    def iter_tool_specs(self) -> tuple[ToolSpec, ...]:
        """The admitted contract of every registered Tool, with its owner."""

        return self.visible_tool_specs()

    def visible_tool_specs(
        self, *, excluded_plugins: frozenset[str] = frozenset()
    ) -> tuple[ToolSpec, ...]:
        """The Tools whose owner is not in ``excluded_plugins``."""

        return tuple(
            tool.spec.model_copy(update={"owner": tool.owner})
            for tool in self._catalog.ordered_tools
            if tool.owner not in excluded_plugins
        )

    def list_handle_specs(
        self, *, excluded_plugins: frozenset[str] = frozenset()
    ) -> tuple[HandleSpec, ...]:
        return tuple(
            handle.declaration.contract
            for handle in self._catalog.handles.values()
            if handle.owners - excluded_plugins
        )

    def handle_modules(self) -> dict[str, frozenset[str]]:
        return {name: handle.modules for name, handle in self._catalog.handles.items()}

    def iter_handle_classes(self) -> tuple[PluginHandleClassSpec, ...]:
        return tuple(handle.declaration for handle in self._catalog.handles.values())

    def list_plugin_tools_for_owner(self, owner: str) -> tuple[ToolSpec, ...]:
        return tuple(
            tool.spec
            for _, tool in sorted(self._catalog.tools.items())
            if owner and tool.owner == owner
        )

    def list_plugin_handles_for_owner(self, owner: str) -> tuple[HandleSpec, ...]:
        return tuple(
            handle.declaration.contract
            for _, handle in sorted(self._catalog.handles.items())
            if owner and handle.owner == owner
        )

    def sandbox_modules(
        self, visible: Iterable[ToolSpec]
    ) -> tuple[BuiltinModuleSpec, ...]:
        """The modules one process injects, restricted to its visible Tools.

        The last entry names no module and injects nothing: it declares every
        Handle class, so the process can resolve a stored Handle.
        """

        names = {spec.qualified_name for spec in visible}
        modules: dict[str, list[ToolClassSpec]] = {}
        for tool in self._catalog.ordered_tools:
            if tool.spec.module and tool.spec.qualified_name in names:
                modules.setdefault(tool.spec.module, []).append(tool.declaration)
        factories = {
            item.module_name: item.factory
            for _, surface in self.tool_surfaces()
            for item in surface.module_handle_factories
        }
        return (
            *(
                BuiltinModuleSpec(
                    module_name=module,
                    tools=tuple(tools),
                    module_handle_factory=factories.get(module),
                )
                for module, tools in modules.items()
            ),
            BuiltinModuleSpec(module_name="", handles=self.iter_handle_classes()),
        )

    def sandbox_top_level_tools(
        self, visible: Iterable[ToolSpec]
    ) -> tuple[ToolClassSpec, ...]:
        names = {spec.name for spec in visible if not spec.module}
        return tuple(
            tool.declaration
            for tool in self._catalog.ordered_tools
            if not tool.spec.module and tool.spec.name in names
        )

    def _callable(self, name: str) -> _Callable | None:
        return self._catalog.callables.get(name.strip())

    def _performers(self, operation: str) -> tuple[_Callable, ...]:
        return self._catalog.performers.get(operation, ())

    def resolve_callable_result_authority(self, callable_name: str) -> MessageAuthority:
        """The result authority one registered visible callable declares.

        A name no registered callable carries raised its syscall as the
        runtime's own step, so it states ``RUNTIME``.
        """

        found = self._callable(callable_name)
        return (
            MessageAuthority.RUNTIME
            if found is None
            else found.contract.result_authority
        )

    def released_call(self, callable_name: str, released: str) -> ReleasedCall | None:
        """How one visible callable states a released name of its calls."""

        found = self._callable(callable_name)
        return next(
            (
                item
                for item in (() if found is None else found.released_as)
                if item.name == released
            ),
            None,
        )

    def names_known_to_hooks(self) -> frozenset[str]:
        """Every name a hook can select a call by: present, and of a release."""

        return frozenset(
            (
                *(item.name for item in self._callables()),
                *(
                    released.name
                    for item in self._callables()
                    for released in item.released_as
                ),
                *(
                    released_result_read(spec.visible_prefix)
                    for spec in self.list_handle_specs()
                    if spec.result_read_later
                ),
            )
        )

    def resolve_callable_documentation(
        self, callable_name: str
    ) -> CallableDocumentation | None:
        """The name man() documents one visible callable under, and its signature."""

        found = self._callable(callable_name)
        if found is None:
            return None
        receiver = found.receiver
        return CallableDocumentation(
            found.name
            if receiver is None
            else f"{receiver.handle_type}.{found.contract.name}",
            found.contract.signature,
        )

    def resolve_syscall_secret_parameters(self, syscall_name: str) -> tuple[str, ...]:
        """Read parameter types from the callables that declare this syscall."""

        return tuple(
            sorted(
                {
                    name
                    for item in self._performers(syscall_name)
                    for name in (
                        *item.contract.secret_parameters,
                        *(
                            secret.path
                            for secret in item.contract.secret_inputs
                            if secret.plaintext_is_secret
                        ),
                    )
                }
            )
        )

    def resolve_tool_secret_inputs(self, tool_name: str) -> tuple[SecretInput, ...]:
        """The secret inputs the named call declares, none if it declares none.

        A call is named by its visible callable name or by the kernel operation
        it issues; the operation's declarations are the union of the callables
        that issue it.
        """

        found = self._callable(tool_name)
        if found is not None:
            return found.contract.secret_inputs
        return tuple(
            dict.fromkeys(
                secret
                for item in self._performers(tool_name)
                for secret in item.contract.secret_inputs
            )
        )

    def syscall_availabilities(
        self, syscall_name: str, *, provider_owner: str | None = None
    ) -> tuple[RegisteredCallableAvailability, ...]:
        """The condition of each registered callable that performs one operation.

        A Plugin's Handle may perform another Plugin's operation, as a browser
        screenshot shows its file: each callable keeps its own condition.
        """

        return tuple(
            item.availability()
            for item in self._performers(syscall_name)
            if provider_owner is None or item.owner == provider_owner
        )

    def resolve_syscall_availability(
        self, syscall_name: str, *, provider_owner: str | None = None
    ) -> RegisteredCallableAvailability | None:
        """Derive one structural condition from the actual registered callables.

        Public names supplied by callers do not participate. Multiple wrappers
        for one native operation must declare the same effective condition.
        """

        conditions = set(
            self.syscall_availabilities(syscall_name, provider_owner=provider_owner)
        )
        if len(conditions) > 1:
            raise ValueError(
                "Registered callables disagree on native operation availability; "
                f"operation={syscall_name!r}"
            )
        return next(iter(conditions), None)

    def resolve_native_handle_spec(self, kind: HandleIdentityKind) -> HandleSpec:
        matches = tuple(
            spec
            for spec in self.list_handle_specs()
            if spec.native_identity_kind is kind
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

    def resolve_produced_handle_spec(self, syscall_name: str) -> HandleSpec | None:
        """The native Handle one producing call declares.

        None once nothing registered makes that call: its Plugin is off.
        """

        performers = tuple(self._performers(syscall_name))
        if not performers:
            return None
        produced = {
            item.contract.handle_type
            if isinstance(item.contract, ToolSpec)
            else item.contract.return_handle_type
            for item in performers
        } - {""}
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


__all__ = [
    "CallableDocumentation",
    "RegisteredCallableAvailability",
    "ToolSurfaceRegistry",
]
