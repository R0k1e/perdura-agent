from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from perdura.abi.plugin.filesystem import (
    ArtifactCopyDisposition,
    ArtifactCopyScope,
    PluginFilesystemPlaneSpec,
)
from perdura.infra.persistence.context.layout import (
    context_filesystem_roots,
    context_store_root,
)
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    artifact_copy_marker_path,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.message_definition_package import VerifiedPluginPackage
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)
from pydantic import ValidationError


def _package(
    *,
    target: str = "weather",
    package_id: str = "resource-weather",
) -> tuple[PinnedPluginArtifactBinding, VerifiedPluginPackage]:
    manifest_bytes = json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "weather",
            "version": "1.0.0",
            "description": "Weather artifacts.",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "filesystem": [
                        {
                            "scope": "run",
                            "package_relative_source": "seeds/task",
                            "plugin_relative_target": target,
                        }
                    ],
                }
            },
        },
        sort_keys=True,
    ).encode("utf-8")
    with TemporaryDirectory(prefix="artifact-package-") as directory:
        source = Path(directory)
        (source / "plugin.json").write_bytes(manifest_bytes)
        files = {
            "dev.perdura/plugin.py": b"def register(ctx): pass\n",
            "seeds/task/config/default.json": b'{"enabled":true}',
        }
        for name, value in files.items():
            artifact = source / name
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(value)
        canonical = build_canonical_plugin_package(source)
    content = canonical.content
    content_digest = canonical.content_digest
    binding = PinnedPluginArtifactBinding(
        name=PluginName("weather"),
        version=PluginVersion("1.0.0"),
        content_digest=content_digest,
        manifest=canonical.manifest,
    )
    package = VerifiedPluginPackage(
        resource_id=ResourceId(package_id),
        content=content,
        content_digest=content_digest,
    )
    return binding, package


def test_artifacts_materialize_only_from_exact_pinned_resource(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    binding, package = _package()

    result = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=tmp_path / ".perdura",
        marker_root=tmp_path / "runtime",
    )

    assert result[0].disposition is ArtifactCopyDisposition.COPIED
    assert (
        tmp_path / ".perdura/plugins/weather/weather/config/default.json"
    ).read_bytes() == b'{"enabled":true}'
    repeated = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=tmp_path / ".perdura",
        marker_root=tmp_path / "runtime",
    )
    assert repeated[0].disposition is ArtifactCopyDisposition.SKIPPED


def test_package_owned_mcp_materializes_the_complete_pinned_package_root(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "filesystem",
                "version": "1.0.0",
                "description": "A package-owned MCP server.",
                "extensions": {"dev.perdura": {"abi": 1}},
            }
        ),
        encoding="utf-8",
    )
    (source / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "server": {
                        "type": "stdio",
                        "command": "./bin/server",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    server = source / "bin" / "server"
    server.parent.mkdir()
    server.write_bytes(b"#!/bin/sh\n")

    package = build_canonical_plugin_package(source)
    binding = PinnedPluginArtifactBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        manifest=package.manifest,
    )
    materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.CONTEXT,
        target_root=tmp_path / "job" / "shared",
        marker_root=tmp_path / "runtime",
    )

    plugin_root = tmp_path / "job/shared/.perdura/plugins/filesystem"
    assert (plugin_root / "plugin.json").is_file()
    assert (plugin_root / "mcp.json").is_file()
    assert (plugin_root / "bin/server").read_bytes() == b"#!/bin/sh\n"
    marker = artifact_copy_marker_path(
        marker_root=tmp_path / "runtime",
        binding=binding,
        scope=ArtifactCopyScope.CONTEXT,
        plugin_relative_target="package-root",
    )
    assert marker.is_file()


def test_binding_digest_mismatch_fails_before_writing(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    binding, package = _package()
    mismatched = binding.model_copy(
        update={"content_digest": PluginContentDigest("b" * 64)}
    )

    with pytest.raises(ValueError, match="binding digest mismatch"):
        materialize_pinned_plugin_artifacts(
            storage_guard=directory_storage_guard(tmp_path, request=request),
            binding=mismatched,
            package=package,
            scope=ArtifactCopyScope.RUN,
            target_root=tmp_path / ".perdura",
            marker_root=tmp_path / "runtime",
        )

    assert tuple(tmp_path.iterdir()) == ()


def test_plugin_relative_target_cannot_escape_its_derived_plugin_namespace(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    binding, package = _package(target="payload")

    materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=tmp_path / ".perdura",
        marker_root=tmp_path / "runtime",
    )

    assert not (tmp_path / "payload").exists()
    assert (tmp_path / ".perdura/plugins/weather/payload/config/default.json").is_file()


def test_the_marker_is_filed_beside_the_bytes_it_describes(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    binding, package = _package(target="nested/payload")

    materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(tmp_path, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=tmp_path / ".perdura",
        marker_root=tmp_path / "runtime",
    )

    marker = artifact_copy_marker_path(
        marker_root=tmp_path / "runtime",
        binding=binding,
        scope=ArtifactCopyScope.RUN,
        plugin_relative_target="nested/payload",
    )
    assert marker.relative_to(tmp_path) == Path(
        "runtime/artifact_copies/weather/run__nested/payload.json"
    )
    assert str(binding.content_digest) in marker.read_text(encoding="utf-8")
    assert (
        tmp_path / ".perdura/plugins/weather/nested/payload/config/default.json"
    ).is_file()


def test_filesystem_spec_rejects_legacy_host_path_fields() -> None:
    with pytest.raises(ValidationError):
        PluginFilesystemPlaneSpec.model_validate(
            {
                "scope": ArtifactCopyScope.RUN,
                "package_source_dir": "seeds/task",
                "target_dir": "weather",
            }
        )


def test_markers_stay_out_of_the_agent_directory_and_rematerializing_is_idempotent(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    context_id = ContextId("workspace-notes")
    roots = context_filesystem_roots(tmp_path, context_id)
    marker_root = context_store_root(tmp_path, context_id) / "runtime-state"
    binding, package = _package()

    def provision() -> ArtifactCopyDisposition:
        return materialize_pinned_plugin_artifacts(
            storage_guard=directory_storage_guard(tmp_path, request=request),
            binding=binding,
            package=package,
            scope=ArtifactCopyScope.RUN,
            target_root=roots.shared,
            marker_root=marker_root,
        )[0].disposition

    assert provision() is ArtifactCopyDisposition.COPIED
    markers = sorted(marker_root.rglob("*.json"))
    contents = [marker.read_bytes() for marker in markers]
    assert provision() is ArtifactCopyDisposition.SKIPPED

    assert markers
    assert [marker.read_bytes() for marker in markers] == contents
    assert not marker_root.is_relative_to(roots.shared)
    assert not marker_root.is_relative_to(roots.workspace)
    assert not any(path.name == "artifact_copies" for path in roots.shared.rglob("*"))
