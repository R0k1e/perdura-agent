"""Declared handle-class mappings for selected runtimes and sandbox residency.

Resolvability is declared at tool load — either by registering the loaded class
or by declaring its module/class binding — so a restored Handle never depends on
which plugin modules happened to be imported first.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.sandbox_bindings import ClassBindingSpec
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import HandleSpec
from perdura.abi.tool.visible_handles import RETIRED_CHANNEL_HANDLE_TYPES
from perdura.primitive.identities import OperationId


def handle_spec_for_class(handle_cls: type[object]) -> HandleSpec:
    spec = getattr(handle_cls, "contract", None)
    if isinstance(spec, HandleSpec):
        return spec
    raise KeyError(
        "handle_spec_for_class missing HandleSpec contract on "
        f"{handle_cls.__module__}.{handle_cls.__name__}"
    )


class HandleClassRegistry:
    """The single authority mapping a declared handle type to its class."""

    def __init__(self) -> None:
        self._classes: dict[str, type[BaseHandle]] = {}
        self._bindings: dict[str, ClassBindingSpec] = {}
        self._contracts: dict[str, HandleSpec] = {}
        self._abi_identities: dict[str, str | None] = {}
        self._resolve_reference: (
            Callable[[PluginModulePackage, PluginCallableReference], object] | None
        ) = None

    def bind_resolver(
        self, resolver: Callable[[PluginModulePackage, PluginCallableReference], object]
    ) -> None:
        if self._resolve_reference is not None and self._resolve_reference != resolver:
            raise ValueError("Handle registry already has a package reference resolver")
        self._resolve_reference = resolver

    def register_class(self, handle_cls: type[BaseHandle]) -> None:
        """Declare one already-loaded handle class at tool load."""

        spec = handle_spec_for_class(handle_cls)
        if spec.handle_type != handle_cls.__name__:
            raise ValueError(
                "HandleClassRegistry.register_class: contract handle_type does not "
                f"name its class; class={handle_cls.__module__}.{handle_cls.__name__} "
                f"handle_type={spec.handle_type!r}"
            )
        registered = self._classes.get(spec.handle_type)
        if registered is not None and registered is not handle_cls:
            raise ValueError(
                "HandleClassRegistry.register_class: conflicting classes for one "
                f"handle type; handle_type={spec.handle_type!r} "
                f"registered={registered.__module__}.{registered.__name__} "
                f"incoming={handle_cls.__module__}.{handle_cls.__name__}"
            )
        self._classes[spec.handle_type] = handle_cls
        if spec.handle_type not in self._contracts:
            self._contracts[spec.handle_type] = spec
        if spec.handle_type not in self._bindings:
            self._bindings[spec.handle_type] = ClassBindingSpec(
                module=handle_cls.__module__, cls=handle_cls.__name__
            )
        if spec.handle_type not in self._abi_identities:
            self._abi_identities[spec.handle_type] = (
                f"{handle_cls.__module__}:{handle_cls.__qualname__}"
                if handle_cls.__module__.startswith("perdura.abi.")
                else None
            )

    def declare(
        self,
        binding: ClassBindingSpec,
        contract: HandleSpec | None = None,
        *,
        abi_identity: str | None = None,
    ) -> None:
        """Declare an admitted class; shared ABI aliases retain one binding."""
        handle_type = contract.handle_type if contract is not None else binding.cls
        existing = self._bindings.get(handle_type)
        existing_contract = self._contracts.get(handle_type)
        shared_abi_alias = (
            abi_identity is not None
            and self._abi_identities.get(handle_type) == abi_identity
            and contract is not None
            and existing_contract == contract
        )
        if existing is not None and existing != binding and not shared_abi_alias:
            raise ValueError(
                "HandleClassRegistry.declare: conflicting bindings for one handle "
                f"type; handle_type={handle_type!r} registered={existing.module!r} "
                f"incoming={binding.module!r}"
            )
        if (
            contract is not None
            and existing_contract is not None
            and existing_contract != contract
        ):
            raise ValueError("Handle declaration conflicts with its admitted contract")
        if existing is None:
            self._bindings[handle_type] = binding
            self._abi_identities[handle_type] = abi_identity
        if contract is not None:
            self._contracts[handle_type] = contract

    def unregister(self, handle_type: str) -> None:
        self._bindings.pop(handle_type, None)
        self._classes.pop(handle_type, None)
        self._contracts.pop(handle_type, None)
        self._abi_identities.pop(handle_type, None)

    def declared_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._bindings))

    def is_declared(self, handle_type: str) -> bool:
        return handle_type in self._bindings

    def is_attribute_target(self, handle_type: str) -> bool:
        return any(
            attribute.return_handle_type == handle_type
            for contract in self._contracts.values()
            for attribute in contract.attributes
        )

    def resolve(self, handle_type: str) -> type[BaseHandle]:
        """Return the declared class for ``handle_type``, importing on demand.

        A retired channel Handle name stored data may carry resolves to the
        channel Handle that replaced it.
        """

        if handle_type in RETIRED_CHANNEL_HANDLE_TYPES:
            handle_type = "ChannelHandle"
        loaded = self._classes.get(handle_type)
        if loaded is not None:
            return loaded
        binding = self._bindings.get(handle_type)
        if binding is None:
            raise KeyError(
                "HandleClassRegistry.resolve: handle type is not declared; "
                f"handle_type={handle_type!r} "
                f"declared_types={self.declared_types()!r}"
            )
        package = binding.package
        resolver = self._resolve_reference
        if package is None or resolver is None:
            raise ValueError(
                "A deferred Handle class requires its admitted package and resolver"
            )
        resolved = resolver(
            package,
            PluginCallableReference(module=binding.module, attribute=binding.cls),
        )
        if not isinstance(resolved, type) or not issubclass(resolved, BaseHandle):
            raise TypeError(
                "HandleClassRegistry.resolve: declared binding is not an ABI "
                f"BaseHandle subclass; handle_type={handle_type!r} "
                f"module={binding.module!r} cls={binding.cls!r} "
                f"resolved={resolved!r}"
            )
        abi_identity = self._abi_identities.get(handle_type)
        if (
            abi_identity is not None
            and abi_identity != f"{resolved.__module__}:{resolved.__qualname__}"
        ):
            raise ValueError("The admitted ABI Handle alias resolved to another class")
        self._classes[handle_type] = resolved
        return resolved

    def decode(self, handle_type: str, data: Mapping[str, object]) -> BaseHandle:
        """Rebuild one stored Handle from its declared type name and identity.

        A retired channel Handle name contributes the capability flags its
        type stood for; the stored identity overrides none of them.
        """

        flags = RETIRED_CHANNEL_HANDLE_TYPES.get(handle_type, {})
        return self.resolve(handle_type).model_validate({**data, **flags})

    def restore_result(
        self,
        reference: HandleResultRef,
        *,
        source_operation_id: OperationId | None,
    ) -> BaseHandle:
        """Rebuild one returned Handle through this runtime's admitted class."""

        handle = self.decode(
            reference.handle_type,
            {field.name: field.value for field in reference.identity},
        )
        if reference.owner_context_id is not None:
            if not source_operation_id:
                raise ValueError(
                    "A Run-returned Handle requires the exact source Run operation"
                )
            handle._result_owner_context_id = reference.owner_context_id
            handle._result_owner_run_id = reference.owner_run_id
            handle._result_source_operation_id = source_operation_id
        return handle


# Sandbox bootstrap owns this process-local instance. Host consumers receive
# the selected Context Plugin registry explicitly.
HANDLE_CLASS_REGISTRY = HandleClassRegistry()


def resolve_declared_handle_class(handle_type: str) -> type[BaseHandle]:
    return HANDLE_CLASS_REGISTRY.resolve(handle_type)


def load_declared_handle_class(handle_type: str) -> type[BaseHandle] | None:
    """The declared class, imported on demand, or None for an undeclared type."""

    if not HANDLE_CLASS_REGISTRY.is_declared(handle_type):
        return None
    return HANDLE_CLASS_REGISTRY.resolve(handle_type)


def restore_declared_handle_result(
    reference: HandleResultRef, source_operation_id: OperationId | None
) -> BaseHandle:
    """Resolve a namespace transfer against the receiving sandbox's registry."""

    return HANDLE_CLASS_REGISTRY.restore_result(
        reference, source_operation_id=source_operation_id
    )


def decode_declared_handle(handle_type: str, data: Mapping[str, object]) -> BaseHandle:
    return HANDLE_CLASS_REGISTRY.decode(handle_type, data)


def handle_spec_for_type_name(handle_type: str) -> HandleSpec:
    return handle_spec_for_class(resolve_declared_handle_class(handle_type))


__all__ = [
    "HANDLE_CLASS_REGISTRY",
    "HandleClassRegistry",
    "decode_declared_handle",
    "handle_spec_for_class",
    "handle_spec_for_type_name",
    "load_declared_handle_class",
    "resolve_declared_handle_class",
    "restore_declared_handle_result",
]
