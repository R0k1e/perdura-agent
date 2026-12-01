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
from perdura.abi.plugin.permission import PERMISSIONS_TOOL_MODULE
from perdura.abi.tool.availability import OWN_SPACE, PERSONAL_ONLY, AgentRole
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import ModuleTier
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage
from perdura.app.ablation_surfaces import WORK_TOOL_MODULE
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.agent_projection import (
    load_agent_definition,
    project_agent_definition,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import PluginContentDigest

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

    with pytest.raises(ValueError):
        install_test_document(
            _context(PluginRegistry()),
            PluginDeclarationDocument(
                content_digest=PluginContentDigest("d" * 64),
                tools=(_declaration(stale),),
            ),
            root=Path(__file__).parent,
        )


def test_static_projection_replaces_a_passage_with_an_already_present_value() -> None:
    base = ("shared\noptional\ntrailer",)
    passage = TaughtPassage(
        module=WORK_TOOL_MODULE, passage="optional", replacement="shared"
    )

    complete = project_agent_definition(
        base_instructions=base,
        tool_docs_snapshot=ToolDocsSnapshot(),
        taught_passages=(passage,),
    )
    withdrawn = project_agent_definition(
        base_instructions=base,
        tool_docs_snapshot=ToolDocsSnapshot(withdrawn_modules=(WORK_TOOL_MODULE,)),
        taught_passages=(passage,),
    )

    assert complete.base_instructions == base
    assert withdrawn.base_instructions[0].splitlines() == [
        "shared",
        "shared",
        "trailer",
    ]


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


def test_the_static_definition_teaches_no_permission_rule_in_either_mode() -> None:
    """Permission rules reach the Agent on a refusal, never in the body."""

    definition = load_agent_definition(step_compute_seconds=60.0)

    def projected(withdrawn: tuple[str, ...]) -> tuple[str, ...]:
        return project_agent_definition(
            base_instructions=definition.base_instructions,
            tool_docs_snapshot=ToolDocsSnapshot(withdrawn_modules=withdrawn),
            taught_passages=definition.taught_passages,
        ).base_instructions

    assert projected(()) == projected((PERMISSIONS_TOOL_MODULE,))


@pytest.mark.parametrize("role", tuple(AgentRole))
def test_role_specific_teaching_follows_the_actual_caller(role: AgentRole) -> None:
    passage = TaughtPassage(
        module=WORK_TOOL_MODULE,
        passage="optional",
        availability=PERSONAL_ONLY,
    )
    projected = project_agent_definition(
        base_instructions=("core\noptional\ntrailer",),
        tool_docs_snapshot=ToolDocsSnapshot(caller_role=role),
        taught_passages=(passage,),
    )
    assert ("optional" in projected.base_instructions[0].splitlines()) == (
        role is AgentRole.PERSONAL
    )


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
    registry.register_skill_taught_passages(
        (
            SkillTaughtPassages(
                skill="example",
                passages=(
                    TaughtPassage(module="example", passage="\noptional"),
                    TaughtPassage(
                        module="management", passage="\nmanager", availability=OWN_SPACE
                    ),
                ),
            ),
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
