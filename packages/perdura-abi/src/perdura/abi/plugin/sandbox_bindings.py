"""Admitted sandbox bindings, independent of Host authoring and registration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from perdura.abi.json import JsonValue
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.tool.specification import HandleSpec, ToolSpec
from pydantic import BaseModel, ConfigDict, Field


class CallableBindingSpec(BaseModel):
    """External callable binding resolved by module and symbol name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str
    callable: str
    package: PluginModulePackage | None = None


class ClassBindingSpec(BaseModel):
    """External class binding resolved by module and symbol name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str
    cls: str
    package: PluginModulePackage | None = None


class ToolClassSpec(BaseModel):
    """One admitted tool's implementation binding and enumerable contract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str
    cls: str
    package: PluginModulePackage | None = None
    contract: ToolSpec
    is_async: bool
    pass_context: bool
    check_failed: ClassBindingSpec | None = None
    init_kwargs: dict[str, JsonValue] = Field(default_factory=dict)
    runtime_kwargs: dict[str, str] = Field(default_factory=dict)


class PluginHandleClassSpec(BaseModel):
    """One admitted Handle binding and its complete enumerable contract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding: ClassBindingSpec
    contract: HandleSpec
    abi_identity: str | None = None


class BuiltinModuleSpec(BaseModel):
    """One agent-visible builtin module, its tool classes, and its handles.

    ``handles`` declares the handle classes this registration owns so the
    sandbox can resolve a restored handle type without relying on the owning
    module having been imported incidentally. A spec with an empty
    ``module_name`` declares handles only and injects no module.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    module_name: str
    description: str = ""
    tools: tuple[ToolClassSpec, ...] = ()
    handles: tuple[PluginHandleClassSpec, ...] = ()
    module_handle_factory: CallableBindingSpec | None = None


def parse_tool_class_specs(
    raw: Sequence[ToolClassSpec | Mapping[str, object]],
) -> tuple[ToolClassSpec, ...]:
    return tuple(
        spec if isinstance(spec, ToolClassSpec) else ToolClassSpec.model_validate(spec)
        for spec in raw
    )


def parse_builtin_module_specs(
    raw: Sequence[BuiltinModuleSpec | Mapping[str, object]],
) -> tuple[BuiltinModuleSpec, ...]:
    return tuple(
        spec
        if isinstance(spec, BuiltinModuleSpec)
        else BuiltinModuleSpec.model_validate(spec)
        for spec in raw
    )


def parse_callable_binding_spec(
    raw: CallableBindingSpec | Mapping[str, object],
) -> CallableBindingSpec:
    if isinstance(raw, CallableBindingSpec):
        return raw
    return CallableBindingSpec.model_validate(raw)
