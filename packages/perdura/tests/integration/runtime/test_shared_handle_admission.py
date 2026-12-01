"""Admission derives shared ABI identity through a package-owned named alias."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    RuleSeverity,
    ValidationTarget,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.validator import validate_plugin_declarations

pytestmark = [
    pytest.mark.contract_family("runtime.plugins"),
    pytest.mark.no_dashboard_release_input,
]


def _validate(tmp_path: Path, source: str) -> PluginValidationResult:
    extension = tmp_path / "dev.perdura"
    extension.mkdir(parents=True)
    (tmp_path / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "shared-handle",
                "version": "1.0.0",
                "description": "Shared handle",
                "extensions": {
                    "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
                },
            }
        ),
        encoding="utf-8",
    )
    (extension / "plugin.py").write_text(source, encoding="utf-8")
    digest = build_canonical_plugin_package(tmp_path).content_digest
    return validate_plugin_declarations(
        ValidationTarget(plugin_dir=tmp_path), content_digest=digest
    )


def test_shared_abi_handle_is_captured_through_its_entrypoint_alias(
    tmp_path: Path,
) -> None:
    result = _validate(
        tmp_path,
        """from perdura.abi.tool.visible_handles import ApprovalRequestHandle as SharedApproval
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(module='comms', handles=(SharedApproval,)))
""",
    )
    assert result.violations == ()
    document = result.declarations
    assert document is not None
    handle = document.tools[0].handles[0]
    assert handle.binding.module == "dev.perdura/plugin.py"
    assert handle.binding.cls == "SharedApproval"
    assert (
        handle.abi_identity == "perdura.abi.tool.visible_handles:ApprovalRequestHandle"
    )
    assert (
        PluginDeclarationDocument.model_validate_json(document.model_dump_json())
        == document
    )


@pytest.mark.parametrize(
    "identity",
    [
        "perdura.abi.tool.visible_handles:ApprovalRequestHandle",
        "perdura.abi.tool.visible_handles:WrongHandle",
        None,
    ],
)
def test_admission_verifies_supplied_shared_handle_identity(
    tmp_path: Path, identity: str | None
) -> None:
    result = _validate(
        tmp_path,
        f"""from perdura.abi.tool.visible_handles import ApprovalRequestHandle
from perdura.abi.plugin.declaration_document import PluginToolSurfaceDocument
from perdura.abi.plugin.sandbox_bindings import (
    PluginHandleClassSpec,
    ClassBindingSpec,
)
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDocument(module='comms', handles=(PluginHandleClassSpec(
        binding=ClassBindingSpec(module='dev.perdura/plugin.py', cls='ApprovalRequestHandle'),
        contract=ApprovalRequestHandle.contract.registered(result_capability=True),
        abi_identity={identity!r}),)))
""",
    )
    if identity == "perdura.abi.tool.visible_handles:ApprovalRequestHandle":
        assert result.violations == ()
        assert result.declarations is not None
    else:
        assert result.declarations is None
        assert any(
            item.severity is RuleSeverity.ERROR
            and "metadata disagrees" in item.remediation.problem
            for item in result.violations
        )


def test_plugin_subclass_does_not_inherit_shared_abi_identity(tmp_path: Path) -> None:
    result = _validate(
        tmp_path,
        """from perdura.abi.tool.visible_handles import ApprovalRequestHandle as SharedApproval
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
class ApprovalRequestHandle(SharedApproval):
    pass
def register(ctx):
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(module='comms', handles=(ApprovalRequestHandle,)))
""",
    )
    assert result.violations == ()
    assert result.declarations is not None
    handle = result.declarations.tools[0].handles[0]
    assert handle.abi_identity is None
    assert handle.binding.module == "dev.perdura/plugin.py"


def test_shared_handle_requires_a_named_package_alias(tmp_path: Path) -> None:
    result = _validate(
        tmp_path,
        """from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
def register(ctx):
    from perdura.abi.tool.visible_handles import ApprovalRequestHandle
    ctx.declare_tool_surface(PluginToolSurfaceDeclaration(module='comms', handles=(ApprovalRequestHandle,)))
""",
    )
    assert result.declarations is None
    assert any(
        "requires a named registration-module alias" in item.remediation.problem
        for item in result.violations
    )
