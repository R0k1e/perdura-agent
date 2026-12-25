"""Public authoring values captured into the admitted declaration document.

Callable leaves name package-local attributes; initializer values are JSON data.
Runtime factories receive capabilities after admission and keep Context or Run
mutable state in returned objects, never in digest-shared module globals.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from pathlib import Path

from perdura.abi.execution.scope_write import ScopeArgument
from perdura.abi.execution.syscall_budget import SyscallCeiling, SyscallEnforcement
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
)
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
    ClassBindingSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.security import secret_parameter_names
from perdura.abi.plugin.ui import UiView
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage
from pydantic import BaseModel, ConfigDict, Field


class PluginOperationDocument(BaseModel):
    """An operation whose callbacks belong to a factory-returned registrar."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    has_preparation: bool
    provider: str = ""
    has_admission: bool = False
    module: str | None = None
    ceiling: SyscallCeiling = SyscallCeiling.INLINE
    enforcement: SyscallEnforcement = SyscallEnforcement.GUARD
    scope_argument: ScopeArgument | None = None


class PluginKernelRegistrarDocument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    factory: PluginCallableReference
    operations: tuple[PluginOperationDocument, ...] = ()
    held_handle_types: frozenset[str] = frozenset()
    resource_type: str | None = None
    binds_plugin_ui: bool = False


def kernel_registrar_document(
    factory: PluginCallableReference,
    operations: Sequence[KernelOperationRegistration],
    *,
    held_handle_types: frozenset[str] = frozenset(),
    resource_type: str | None = None,
    binds_plugin_ui: bool = False,
) -> PluginKernelRegistrarDocument:
    """Capture operation facts; callbacks stay in the runtime factory."""

    return PluginKernelRegistrarDocument(
        factory=factory,
        held_handle_types=held_handle_types,
        resource_type=resource_type,
        binds_plugin_ui=binds_plugin_ui,
        operations=tuple(
            PluginOperationDocument(
                name=operation.name,
                has_preparation=operation.prepare is not None,
                has_admission=operation.admission is not None,
                module=operation.module,
                ceiling=operation.ceiling,
                enforcement=operation.enforcement,
                scope_argument=operation.scope_argument,
            )
            for operation in operations
        ),
    )


def tool_class_spec(tool_class: type[Tool]) -> ToolClassSpec:
    call = tool_class.__call__
    parameters = tuple(inspect.signature(call).parameters.values())[1:]
    failure = getattr(tool_class, "CheckFailed", None)
    return ToolClassSpec(
        module=tool_class.__module__,
        cls=tool_class.__qualname__,
        contract=tool_class.contract.model_copy(
            update={"secret_parameters": secret_parameter_names(call)}
        ),
        is_async=inspect.iscoroutinefunction(call),
        pass_context=bool(parameters and parameters[0].name == "ctx"),
        check_failed=(
            ClassBindingSpec(
                module=tool_class.__module__,
                cls=f"{tool_class.__qualname__}.CheckFailed",
            )
            if isinstance(failure, type) and issubclass(failure, BaseException)
            else None
        ),
        runtime_kwargs=dict(getattr(tool_class, "bootstrap_runtime_kwargs", {})),
    )


class PluginToolSurfaceDeclaration(BaseModel):
    """Declaration packet for canonical tool/public API contracts.

    This is the declaration-time owner for the agent-visible tool surface:

    - module docs ownership
    - top-level prompt ownership
    - fallback field-doc ownership
    - public tool / handle signature catalogs

    ``doc_parent_module_name`` only applies when ``module`` is empty (bare
    top-level tools). It attaches those tools to an existing module node for
    doc-tree discovery (``man(module)``, the ``[modules]`` listing) without
    changing how they bind in the sandbox namespace — that stays governed by
    ``module`` alone.

    Public signatures carried by the declared tools and handles must already be
    directly callable on first read. Do not rely on declaration-side prose or
    fallback field docs to hide the real argument/result shape behind a local
    request/response type name. Expand first-call fragments such as
    ``InputField`` or ``ChoiceOption`` inline when those fragments participate
    in public payload construction.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    module: str = ""
    doc_parent_module_name: str = ""
    tools: tuple[type[Tool], ...] = Field(default_factory=tuple)
    handles: tuple[type[object], ...] = Field(default_factory=tuple)
    module_docs: tuple[PluginModuleDocsDeclaration, ...] = Field(default_factory=tuple)
    module_shape_docs: tuple[PluginModuleShapeDocsDeclaration, ...] = Field(
        default_factory=tuple
    )
    top_level_shape_docs: tuple[PluginTopLevelShapeDocsDeclaration, ...] = Field(
        default_factory=tuple
    )
    module_handle_factories: tuple[PluginModuleHandleFactoryDeclaration, ...] = Field(
        default_factory=tuple
    )
    kernel_op_registrars: tuple[PluginKernelRegistrarDocument, ...] = Field(
        default_factory=tuple
    )
    # Passages of this declaration's docs, tools, Handles or Shapes that teach
    # another tool module; each is dropped wherever that module is withdrawn.
    taught_passages: tuple[TaughtPassage, ...] = Field(default_factory=tuple)
    # Passages of this Plugin's own Skill bodies that teach another tool
    # module. A Skill body is read from the package when it is pinned, so
    # its passages are checked against it there.
    skill_taught_passages: tuple[SkillTaughtPassages, ...] = Field(
        default_factory=tuple
    )


class PluginUiSurfaceDeclaration(BaseModel):
    """Declaration packet for plugin UI contribution."""

    model_config = ConfigDict(frozen=True)

    view: UiView
    plugin_root: Path | None = None
    dashboard_debug_only: bool = False


class PluginModuleDocsDeclaration(BaseModel):
    """Module docs attached to a tool surface declaration.

    Module docs own static first-hop prompt text and ``man()`` fallback prose
    only. Runtime next-step guidance belongs to guide surfaces, not here.

    ``tier`` is how the module presents itself in ``[Capabilities]``. A root
    module declares one; a child module left at ``None`` takes its parent's.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    module_name: str
    docs: ModuleDocs
    parent_module_name: str = ""
    tier: ModuleTier | None = None


class PluginModuleShapeDocsDeclaration(BaseModel):
    """Fallback field docs attached to one module.

    These docs support low-frequency ``man()`` detail only. They must not be
    used as an excuse to keep the public signature opaque.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    module_name: str
    shapes: tuple[ShapeDoc, ...]


class PluginTopLevelShapeDocsDeclaration(BaseModel):
    """Fallback field docs attached to one top-level tool.

    Top-level tools use the same fallback-doc path as module tools; they are
    not a weaker side channel.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    tool_name: str
    shapes: tuple[ShapeDoc, ...]


class PluginModuleHandleFactoryDeclaration(BaseModel):
    """Module handle factory attached to a tool surface declaration.

    The factory binds a real module node to runtime handle creation. It does
    not authorize fake dotted hierarchy or inferred child namespaces.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    module_name: str
    factory: CallableBindingSpec


PluginToolSurfaceDeclaration.model_rebuild()
