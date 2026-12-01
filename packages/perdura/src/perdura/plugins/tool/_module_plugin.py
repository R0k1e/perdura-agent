"""Shared registration helper for concrete built-in tool module plugins."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declarations import (
    PluginKernelRegistrarDocument,
    PluginModuleDocsDeclaration,
    PluginModuleHandleFactoryDeclaration,
    PluginModuleShapeDocsDeclaration,
    PluginToolSurfaceDeclaration,
    PluginTopLevelShapeDocsDeclaration,
)
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
)
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage

type TopLevelToolShapeDocsEntry = tuple[str, tuple[ShapeDoc, ...]]


def register_builtin_tool_module(
    ctx: PluginContext,
    module_name: str,
    *,
    tools: tuple[type[Tool], ...],
    handles: tuple[type, ...] = (),
    module_docs: ModuleDocs | None = None,
    tier: ModuleTier | None = None,
    module_shape_docs: tuple[ShapeDoc, ...] = (),
    parent_module_name: str = "",
    module_handle_factory: CallableBindingSpec | None = None,
    kernel_op_registrars: tuple[PluginKernelRegistrarDocument, ...] = (),
    taught_passages: tuple[TaughtPassage, ...] = (),
    skill_taught_passages: tuple[SkillTaughtPassages, ...] = (),
) -> None:
    """Register contracts for one concrete bundled tool module.

    Design rules for the registered public surface:

    - module docs own only first-hop prompt text and ``man()`` fallback prose
    - ``tier`` is how the module presents itself in ``[Capabilities]``; a
      root module declares it, a child module omits it to take its parent's
    - tool / handle contracts own the callable signature surface
    - public signatures use ``await`` for asynchronous calls and no prefix for
      synchronous calls, with explicit argument and return types
    - complex payloads must be expanded inline until the first call is
      self-sufficient
    - fallback field docs may add low-frequency detail, but must not be the
      first place where the agent learns the real call shape
    """
    module_docs_declarations = ()
    if module_docs is not None:
        module_docs_declarations = (
            PluginModuleDocsDeclaration(
                module_name=module_name,
                docs=module_docs,
                parent_module_name=parent_module_name,
                tier=tier,
            ),
        )
    module_handle_factory_declarations = ()
    if module_handle_factory is not None:
        module_handle_factory_declarations = (
            PluginModuleHandleFactoryDeclaration(
                module_name=module_name,
                factory=module_handle_factory,
            ),
        )
    module_shape_docs_declarations = ()
    if module_shape_docs:
        module_shape_docs_declarations = (
            PluginModuleShapeDocsDeclaration(
                module_name=module_name,
                shapes=module_shape_docs,
            ),
        )
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            module=module_name,
            tools=tools,
            handles=handles,
            module_docs=module_docs_declarations,
            module_shape_docs=module_shape_docs_declarations,
            module_handle_factories=module_handle_factory_declarations,
            kernel_op_registrars=kernel_op_registrars,
            taught_passages=taught_passages,
            skill_taught_passages=skill_taught_passages,
        )
    )


def register_builtin_top_level_tools(
    ctx: PluginContext,
    *,
    tools: tuple[type[Tool], ...] = (),
    handles: tuple[type, ...] = (),
    top_level_shape_docs: tuple[TopLevelToolShapeDocsEntry, ...] = (),
    doc_parent_module_name: str = "",
    kernel_op_registrars: tuple[PluginKernelRegistrarDocument, ...] = (),
    taught_passages: tuple[TaughtPassage, ...] = (),
) -> None:
    """Register selected bundled top-level tool contracts.

    Top-level tools follow the same contract rules as module tools. They are
    not a weaker side channel:

    - first-hop prompt summary is minimal static text only
    - callable signatures stay in registered tool / handle contracts
    - fallback field docs are first-class and shared with module rendering
    - public signatures must be directly callable without local type-name
      lookup
    - first-call fragments such as ``InputField`` / ``ChoiceOption`` must be
      expanded inline when top-level tools use them

    ``doc_parent_module_name`` attaches these bare tools to an existing module
    node for doc-tree discovery only; it does not change their bare sandbox
    binding.
    """
    top_level_shape_doc_declarations = tuple(
        PluginTopLevelShapeDocsDeclaration(tool_name=tool_name, shapes=shapes)
        for tool_name, shapes in top_level_shape_docs
        if tool_name and shapes
    )
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=tools,
            handles=handles,
            top_level_shape_docs=top_level_shape_doc_declarations,
            doc_parent_module_name=doc_parent_module_name,
            kernel_op_registrars=kernel_op_registrars,
            taught_passages=taught_passages,
        )
    )
