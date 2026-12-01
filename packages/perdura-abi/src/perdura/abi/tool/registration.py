"""Built-in tool and handle contract registry."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar, Protocol

from perdura.abi.tool.handle import ResultCapability
from perdura.abi.tool.specification import (
    HandleSpec,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
)


class ToolContractClass(Protocol):
    contract: ClassVar[ToolSpec]
    __perdura_builtin_tool_module__: ClassVar[str]


class HandleContractClass(Protocol):
    contract: ClassVar[HandleSpec]
    __perdura_builtin_handle__: ClassVar[bool]


type ToolClass = type[ToolContractClass]
type HandleClass = type[HandleContractClass]


@dataclass
class ContractRegistry:
    """In-memory composition-root registry for tool and handle contracts."""

    _tools: dict[str, ToolSpec] = field(default_factory=dict)
    _handles: dict[str, HandleSpec] = field(default_factory=dict)
    _tool_owners: dict[str, str] = field(default_factory=dict)
    _handle_owners: dict[str, str] = field(default_factory=dict)

    def register_tool(self, spec: ToolSpec, *, owner: str = "") -> None:
        key = spec.qualified_name
        if key in self._tools:
            raise ValueError(f"ContractRegistry.register_tool duplicate tool {key!r}")
        self._tools[key] = spec
        if owner:
            self._tool_owners[key] = owner

    def register_handle(self, spec: HandleSpec, *, owner: str = "") -> None:
        key = spec.handle_type
        if key in self._handles:
            raise ValueError(
                f"ContractRegistry.register_handle duplicate handle {key!r}"
            )
        # A caller that holds the class states its result capability; one that
        # holds only the spec leaves the AsyncResult protocol to decide.
        self._handles[key] = spec.registered(result_capability=spec.result_read_later)
        if owner:
            self._handle_owners[key] = owner

    def get_tool(self, qualified_name: str) -> ToolSpec:
        spec = self._tools.get(qualified_name)
        if spec is None:
            raise KeyError(f"ContractRegistry.get_tool missing tool {qualified_name!r}")
        return spec

    def get_handle(self, handle_type: str) -> HandleSpec:
        spec = self._handles.get(handle_type)
        if spec is None:
            raise KeyError(
                f"ContractRegistry.get_handle missing handle {handle_type!r}"
            )
        return spec

    def tools_for_owner(self, owner: str) -> tuple[ToolSpec, ...]:
        keys = sorted(
            key
            for key, stored_owner in self._tool_owners.items()
            if stored_owner == owner
        )
        return tuple(self._tools[key] for key in keys)

    def handles_for_owner(self, owner: str) -> tuple[HandleSpec, ...]:
        keys = sorted(
            key
            for key, stored_owner in self._handle_owners.items()
            if stored_owner == owner
        )
        return tuple(self._handles[key] for key in keys)

    def unregister_owner(self, owner: str) -> None:
        tool_keys = tuple(
            key
            for key, stored_owner in self._tool_owners.items()
            if stored_owner == owner
        )
        for key in tool_keys:
            self._tools.pop(key, None)
            self._tool_owners.pop(key, None)
        handle_keys = tuple(
            key
            for key, stored_owner in self._handle_owners.items()
            if stored_owner == owner
        )
        for key in handle_keys:
            self._handles.pop(key, None)
            self._handle_owners.pop(key, None)

    def validate_references(self) -> None:
        handle_names = set(self._handles)
        for tool in self._tools.values():
            if tool.handle_type and tool.handle_type not in handle_names:
                raise ValueError(
                    "ContractRegistry.validate_references: "
                    f"tool {tool.qualified_name!r} references missing handle "
                    f"{tool.handle_type!r}"
                )
            if tool.return_kind is ToolReturnKind.ASYNC_HANDLE:
                self._validate_async_target(
                    producer=tool.qualified_name,
                    handle_type=tool.handle_type,
                )
        for handle in self._handles.values():
            for attribute in handle.attributes:
                if attribute.return_handle_type not in handle_names:
                    raise ValueError(
                        f"{handle.handle_type}.{attribute.name} references missing handle {attribute.return_handle_type!r}"
                    )
            for method in handle.methods:
                if (
                    method.return_handle_type
                    and method.return_handle_type not in handle_names
                ):
                    raise ValueError(
                        "ContractRegistry.validate_references: "
                        f"{handle.handle_type}.{method.name} references missing "
                        f"handle {method.return_handle_type!r}"
                    )
                if method.return_kind is ToolReturnKind.ASYNC_HANDLE:
                    self._validate_async_target(
                        producer=f"{handle.handle_type}.{method.name}",
                        handle_type=method.return_handle_type,
                    )

    def _validate_async_target(self, *, producer: str, handle_type: str) -> None:
        target = self._handles.get(handle_type)
        if target is None:
            return
        if target.result_read_later:
            return
        raise ValueError(
            "ContractRegistry.validate_references: producer "
            f"{producer!r} declares ASYNC_HANDLE targeting {handle_type!r}, "
            "but the target yields no result read later: it is neither a "
            "ResultCapability nor declares AsyncResult"
        )


def builtin_tool[ToolClassT: ToolContractClass](
    *, module: str
) -> Callable[[type[ToolClassT]], type[ToolClassT]]:
    """Attach declarative builtin-tool metadata without global registration."""

    def _decorate(tool_class: type[ToolClassT]) -> type[ToolClassT]:
        tool_class.__perdura_builtin_tool_module__ = module
        return tool_class

    return _decorate


def validate_handle_attributes(handle_class: type, spec: HandleSpec) -> None:
    for attribute in spec.attributes:
        descriptor = inspect.getattr_static(handle_class, attribute.name, None)
        if (
            not isinstance(descriptor, property)
            or descriptor.fget is None
            or inspect.iscoroutinefunction(descriptor.fget)
        ):
            raise ValueError(
                f"{spec.handle_type}.{attribute.name} must be a synchronous property"
            )


def builtin_handle[HandleClassT: HandleContractClass](
    handle_class: type[HandleClassT],
) -> type[HandleClassT]:
    """Attach declarative builtin-handle metadata without global registration."""

    spec = handle_class.contract
    validate_handle_attributes(handle_class, spec)
    for protocol in spec.protocols:
        for method in protocol.methods():
            if not hasattr(handle_class, method.name):
                raise TypeError(
                    "builtin_handle: declared protocol has no shared or concrete "
                    f"implementation; handle_type={spec.handle_type!r} "
                    f"protocol={protocol.kind.value!r} method={method.name!r}"
                )
    _require_result_digest_matches_reader(handle_class, spec)
    handle_class.__perdura_builtin_handle__ = True
    return handle_class


def _require_result_digest_matches_reader(handle_class: type, spec: HandleSpec) -> None:
    """Refuse a result Handle whose ``get`` form and ``result_digest`` disagree.

    A delivered ``handle.ready`` states the digest ``get`` declares, so a
    digest ``get`` needs the one function both call, and a value ``get``
    must not carry one nothing reads.
    """

    if not issubclass(handle_class, ResultCapability):
        return
    reader = spec.result_reader()
    if reader is None or reader.return_kind is not ToolReturnKind.VALUE:
        return
    declares = handle_class.declares_result_digest()
    if (reader.gist is ToolGist.DIGEST) == declares:
        return
    raise TypeError(
        "builtin_handle: a result Handle's get form and its result_digest must "
        f"agree; handle_type={spec.handle_type!r} "
        f"get_gist={None if reader.gist is None else reader.gist.value!r} "
        f"defines_result_digest={declares!r}; a get that declares 'digest' "
        "defines result_digest, and one that declares 'value' defines none"
    )


__all__ = [
    "ContractRegistry",
    "builtin_handle",
    "builtin_tool",
]
