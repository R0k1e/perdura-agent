"""Withdrawn capabilities change only their declared documentation passages."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.plugin_documents import install_test_document
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginToolSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginModuleDocsDeclaration,
)
from perdura.abi.tool.availability import OWN_SPACE, AgentRole
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.declaration_document import PluginDeclarationCollector
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import PluginContentDigest

WORK_TOOL_MODULE = "work"
_PASSAGE = TaughtPassage(module=WORK_TOOL_MODULE, passage="\noptional")
_DOCS = ModuleDocs(
    prompt_summary="core\noptional\ntrailer",
    info_doc="detail",
)


def _context(registry: PluginRegistry) -> PluginContext:
    return PluginContext(
        plugin_name="runtime",
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )


def _declaration(passage: TaughtPassage) -> PluginToolSurfaceDocument:
    return PluginToolSurfaceDocument(
        module_docs=(
            PluginModuleDocsDeclaration(
                module_name="demo", docs=_DOCS, tier=ModuleTier.STANDARD
            ),
        ),
        taught_passages=(passage,),
    )


def _snapshot(
    withdrawn: frozenset[str], passage: TaughtPassage = _PASSAGE
) -> ToolDocsSnapshot:
    registry = PluginRegistry(withdrawn_tool_modules=withdrawn)
    context = _context(registry)
    install_test_document(
        context,
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("d" * 64),
            tools=(_declaration(passage),),
        ),
        root=Path(__file__).parent,
    )
    return registry.build_tool_docs_snapshot()


def test_a_run_that_withdraws_the_module_drops_only_the_passage() -> None:
    complete = _snapshot(frozenset()).module_docs["demo"]
    withdrawn = _snapshot(frozenset({WORK_TOOL_MODULE})).module_docs["demo"]

    assert complete == _DOCS
    assert withdrawn.prompt_summary.splitlines() == ["core", "trailer"]
    assert withdrawn.info_doc == complete.info_doc


def test_the_snapshot_records_the_withdrawn_set() -> None:
    assert _snapshot(frozenset()).withdrawn_modules == ()
    assert _snapshot(frozenset({WORK_TOOL_MODULE})).withdrawn_modules == (
        WORK_TOOL_MODULE,
    )


def test_a_passage_no_declared_text_holds_is_refused() -> None:
    stale = TaughtPassage(module=WORK_TOOL_MODULE, passage="A sentence nowhere.")

    collector = PluginDeclarationCollector(
        content_digest=PluginContentDigest("d" * 64), plugin_name="demo"
    )
    collector.declare_tool_surface(_declaration(stale))

    with pytest.raises(ValueError, match="A sentence nowhere"):
        collector.document()


def test_plugin_registration_keeps_the_declared_replacement() -> None:
    replacement = TaughtPassage(
        module=WORK_TOOL_MODULE, passage="\noptional", replacement="\ncore"
    )
    withdrawn = _snapshot(frozenset({WORK_TOOL_MODULE}), replacement)

    assert withdrawn.module_docs["demo"].prompt_summary.splitlines() == [
        "core",
        "core",
        "trailer",
    ]


@pytest.mark.parametrize(
    "role, withdrawn, remaining",
    (
        (AgentRole.WORKSPACE, (), ["core", "optional", "manager", "trailer"]),
        (AgentRole.CHILD, (), ["core", "optional", "trailer"]),
        (AgentRole.WORKSPACE, ("example",), ["core", "manager", "trailer"]),
        (AgentRole.CHILD, ("example",), ["core", "trailer"]),
    ),
)
def test_active_skill_uses_the_context_snapshot(role, withdrawn, remaining):
    registry = PluginRegistry()
    registry.register_tool_surface(
        PluginToolSurfaceDocument(
            skill_taught_passages=(
                SkillTaughtPassages(
                    skill="example",
                    passages=(
                        TaughtPassage(module="example", passage="\noptional"),
                        TaughtPassage(
                            module="management",
                            passage="\nmanager",
                            availability=OWN_SPACE,
                        ),
                    ),
                ),
            )
        ),
        owner="example-owner",
    )
    body = "core\noptional\nmanager\ntrailer"
    projected = registry.taught_skill_body(
        owner="example-owner",
        skill="example",
        body=body,
        snapshot=ToolDocsSnapshot(caller_role=role, withdrawn_modules=withdrawn),
    )
    assert projected.splitlines() == remaining
    assert (
        registry.taught_skill_body(owner="example-owner", skill="example", body=body)
        == body
    )
