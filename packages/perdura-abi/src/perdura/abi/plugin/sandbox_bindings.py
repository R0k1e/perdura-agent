"""Admitted sandbox bindings, independent of Host authoring and registration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from perdura.abi.json import JsonValue
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.tool.specification import HandleSpec, ToolSpec
from pydantic import BaseModel, ConfigDict, Field, model_validator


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
    native_method_signatures: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda signatures: not signatures
    )
    """A native CodeRun's call signatures when its admitted methods differ from a Step."""

    @model_validator(mode="after")
    def _validate_native_signatures(self) -> PluginHandleClassSpec:
        methods = {method.name: method for method in self.contract.custom_methods}
        for name, signature in self.native_method_signatures.items():
            if name not in methods:
                raise ValueError(
                    f"Native signature names an undeclared custom method: {name}"
                )
            # Run the usual method contract validation on the projected signature.
            type(methods[name]).model_validate(
                {**methods[name].model_dump(), "signature": signature}
            )
        return self

    def native_contract(self, spec: HandleSpec) -> HandleSpec:
        """Project native signatures without changing the selected Handle membership."""
        if not self.native_method_signatures:
            return spec
        return spec.model_copy(
            update={
                "custom_methods": tuple(
                    method.model_copy(
                        update={"signature": self.native_method_signatures[method.name]}
                    )
                    if method.name in self.native_method_signatures
                    else method
                    for method in spec.custom_methods
                )
            }
        )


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
