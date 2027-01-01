"""Persisted declarations retain contracts without carrying live implementations."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.plugin.declaration_document import (
    PLUGIN_DECLARATION_FORMAT_REVISION,
    PluginDeclarationDocument,
    PluginHookDocument,
    PluginHookSurfaceDocument,
    PluginToolSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginModuleDocsDeclaration,
    PluginOperationDocument,
    PluginToolSurfaceDeclaration,
    tool_class_spec,
)
from perdura.abi.plugin.hooks import HookPhase
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    kernel_op,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.sandbox_bindings import (
    ToolClassSpec,
)
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.tool.visible_handles import ApprovalRequestHandle
from perdura.app.plugin_host.declaration_document import PluginDeclarationCollector
from perdura.plugins.builtin.browser.docs import get_module_docs
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceStoreSecretTool,
)
from perdura.plugins.builtin.file.file_ops import ShowTool
from perdura.plugins.builtin.shell.driver import ShellNewSessionTool
from perdura.primitive.identities import PluginContentDigest, PluginName


def test_declarations_round_trip_without_loading_the_named_runtime() -> None:
    digest = PluginContentDigest("a" * 64)
    collector = PluginDeclarationCollector(content_digest=digest)
    collector.declare_hook_surface(
        PluginHookSurfaceDocument(
            hooks=(
                PluginHookDocument(
                    name="record_use",
                    phase=HookPhase.TOOL_PRE_USE,
                    factory=PluginCallableReference(
                        module="runtime", attribute="make_hook"
                    ),
                    tool_names=frozenset({"example.use"}),
                ),
            )
        )
    )

    document = collector.document()
    restored = PluginDeclarationDocument.model_validate_json(document.model_dump_json())

    assert restored == document
    assert restored.content_digest == digest
    assert restored.hooks[0].hooks[0].name == "record_use"
    assert restored.format_revision == PLUGIN_DECLARATION_FORMAT_REVISION
    assert restored.provided_surfaces() == frozenset({PluginSurface.HOOK})


@pytest.mark.parametrize(
    "capability",
    ("secrets", "egress", "implementations", "shell_runtime", "host_plugin_registry"),
)
def test_registration_receives_no_runtime_capability(capability: str) -> None:
    collector = PluginDeclarationCollector(content_digest=PluginContentDigest("b" * 64))

    with pytest.raises(AttributeError):
        getattr(collector, capability)


def test_document_refuses_a_live_callable() -> None:
    with pytest.raises(ValueError):
        PluginHookDocument(
            name="record_use",
            phase=HookPhase.TOOL_PRE_USE,
            factory=lambda: None,
        )


async def test_selected_kernel_method_binds_the_acquired_owner() -> None:
    class Registrar:
        def __init__(self, label: str) -> None:
            self.label = label

        async def call(self, method: str, value: str) -> str:
            return f"{self.label}:{method}:{value}"

    operation = KernelOperationRegistration(
        name="example.call",
        provider=KernelMethodBinding(Registrar.call, "method", owner_type=Registrar),
        ceiling=SyscallCeiling.INLINE,
    )
    first = operation.bind_to(Registrar("first"))
    second = operation.bind_to(Registrar("second"))

    assert await first.provider("value") == "first:method:value"
    assert await second.provider("value") == "second:method:value"


@pytest.mark.parametrize("declare", [kernel_op, KernelOperationRegistration])
def test_an_operation_that_omits_its_class_has_the_released_second(declare) -> None:
    async def provider(arguments: object, context: object) -> None:
        del arguments, context

    operation = declare(name="example.call", provider=provider)

    assert operation.ceiling is SyscallCeiling.INLINE


def test_a_plugin_document_without_a_class_loads() -> None:
    document = PluginOperationDocument.model_validate_json(
        '{"name": "example.call", "has_preparation": true}'
    )

    assert document.ceiling is SyscallCeiling.INLINE


def test_stored_tool_contract_preserves_its_secret_argument_positions() -> None:
    module = ModuleType("admission")
    module.WorkspaceStoreSecretTool = WorkspaceStoreSecretTool
    collector = PluginDeclarationCollector(
        content_digest=PluginContentDigest("c" * 64), registration_module=module
    )
    collector.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            module="workspace.secrets", tools=(WorkspaceStoreSecretTool,)
        )
    )
    document = collector.document()
    assert document.tools[0].tools[0].contract.secret_parameters == ("secret_value",)


def test_stored_handle_contract_preserves_its_result_read_capability() -> None:
    module = ModuleType("admission")
    module.ApprovalRequestHandle = ApprovalRequestHandle
    collector = PluginDeclarationCollector(
        content_digest=PluginContentDigest("f" * 64), registration_module=module
    )
    collector.declare_tool_surface(
        PluginToolSurfaceDeclaration(handles=(ApprovalRequestHandle,))
    )

    document = collector.document()

    assert document.tools[0].handles[0].contract.result_read_later is True


def test_a_tool_initializer_cannot_carry_a_live_object() -> None:
    spec = tool_class_spec(ShellNewSessionTool)

    with pytest.raises(ValueError):
        ToolClassSpec.model_validate(
            {**spec.model_dump(), "init_kwargs": {"live": lambda: None}}
        )


def test_stored_declarations_refuse_a_machine_specific_runtime_root(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("d" * 64)
    package = PluginModulePackage(
        name=PluginName("tool-shell"), content_digest=digest, root=tmp_path
    )
    bound = tool_class_spec(ShellNewSessionTool).model_copy(update={"package": package})

    with pytest.raises(ValueError, match="runtime package roots"):
        PluginDeclarationDocument(
            content_digest=digest,
            tools=(PluginToolSurfaceDocument(tools=(bound,)),),
        )


@pytest.mark.parametrize(
    "declaration",
    (
        PluginToolSurfaceDeclaration(tools=(ShowTool,)),
        PluginToolSurfaceDeclaration(
            module="browser",
            module_docs=(
                PluginModuleDocsDeclaration(
                    module_name="browser", docs=get_module_docs()
                ),
            ),
        ),
    ),
    ids=("show", "browser"),
)
def test_admitted_bound_contracts_round_trip_as_complete_data(
    declaration: PluginToolSurfaceDeclaration,
) -> None:
    collector = PluginDeclarationCollector(content_digest=PluginContentDigest("e" * 64))
    collector.declare_tool_surface(declaration)

    document = collector.document()

    assert (
        PluginDeclarationDocument.model_validate_json(document.model_dump_json())
        == document
    )
