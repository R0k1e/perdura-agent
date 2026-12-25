"""Skill bodies resolve from the exact Context Plugin package pin."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from helpers.instance_rows import with_views
from helpers.instance_state import build_empty_instance_state
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.artifact_materializer import (
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    read_plugin_package_contents,
)
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    ResourceId,
)


def _package(source: Path, *, references: bool = False):
    source.mkdir()
    (source / "SKILL.md").write_bytes(
        b"---\nname: review-code\ndescription: Review.\n---\n# Review body\n"
    )
    if references:
        (source / "references").mkdir()
        (source / "references" / "rules.md").write_bytes(b"# Rules\nCheck all.\n")
    return CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(source)


def _use_cases() -> PluginUseCases:
    return PluginUseCases(
        PluginRegistry(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        CanonicalPluginArchiveAdapter(
            process_scratch_for_tests(),
            validate_declarations=run_sandbox_checks,
        ),
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
    )


def test_resolved_skill_body_comes_from_the_catalog_package(tmp_path: Path) -> None:
    package = _package(tmp_path / "review")
    context_id = ContextId("research")
    binding = PluginBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        binding_message_id=MessageId("bound-review"),
    )
    context = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Research",
        instructions="Review",
        declarations=ContextDeclarations(plugin_bindings=(binding,)),
    )
    catalog_package = PluginCatalogPackage(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        package_id=ResourceId("review-package"),
        manifest=package.manifest,
        admission_message_id=MessageId("admitted-review"),
        admitted_for=context_id,
    )
    runtime = MagicMock()
    runtime.state = with_views(
        build_empty_instance_state(),
        plugins=InstancePluginState(packages=(catalog_package,)),
        resources=ResourceState(
            scope=ResourceScope.INSTANCE,
            records=(
                ResourceRecord(
                    resource_id=catalog_package.package_id,
                    digest=ResourceDigest(str(package.content_digest)),
                    size=ByteCount(len(package.content)),
                    media_type=MediaType("application/zip"),
                    locator=canonical_resource_locator(
                        ResourceDigest(str(package.content_digest))
                    ),
                ),
            ),
        ),
    )
    runtime.instance_resource_service.return_value.content.return_value = (
        package.content
    )

    (skill,) = _use_cases().effective_skills(
        runtime, configuration=resolve_context(ContextLineage(nodes=(context,)))
    )
    contents = read_plugin_package_contents(
        skill.content, expected_digest=skill.content_digest
    )

    assert skill.declaration.name == "review-code"
    assert "# Review body" in contents.member(skill.declaration.entrypoint).decode()


def test_skill_references_materialize_from_the_exact_pinned_package(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    package = _package(tmp_path / "review", references=True)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=workdir / ".perdura",
        marker_root=tmp_path / "runtime",
    )

    rules = workdir / ".perdura/skills/review-code/review-code/references/rules.md"
    assert rules.read_bytes() == b"# Rules\nCheck all.\n"
