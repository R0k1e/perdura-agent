from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.infra.plugin.draft import (
    checkout_plugin_package_draft,
    resolve_plugin_draft_path,
    resolve_plugin_install_source,
)
from perdura.infra.plugin.package_archive import (
    build_canonical_plugin_package,
    discover_plugin_mcp_servers,
    discover_plugin_skills,
    read_plugin_package_contents,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.identities import ContextId, RunId


def _write_plugin(root: Path) -> None:
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "existing-plugin",
                "version": "1.2.3",
                "description": "Existing executable Plugin",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    entrypoint_root = root / "dev.perdura"
    entrypoint_root.mkdir()
    (entrypoint_root / "plugin.py").write_text(
        "def register(ctx):\n    del ctx\n",
        encoding="utf-8",
    )


def _write_skill(root: Path, *, version: str | None = None) -> bytes:
    root.mkdir()
    version_line = "" if version is None else f'metadata:\n  version: "{version}"\n'
    content = (
        "---\n"
        "name: review-code\n"
        "description: Review code with the repository rules.\n"
        f"{version_line}"
        "---\n"
        "# Review code\n\n"
        "Inspect the complete change.\n"
    ).encode()
    (root / "SKILL.md").write_bytes(content)
    references = root / "references"
    references.mkdir()
    (references / "checklist.md").write_bytes(b"# Checklist\n")
    return content


def _entries(content: bytes) -> dict[str, bytes]:
    with ZipFile(BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _projection(
    *,
    workdir: Path,
    private_root: Path,
    shared_root: Path,
) -> ContextFilesystemProjection:
    workdir.mkdir(parents=True, exist_ok=True)
    private_root.mkdir(parents=True, exist_ok=True)
    shared_root.mkdir(parents=True, exist_ok=True)
    return ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        workdir=workdir,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=shared_root,
        user_root=workdir,
    )


def test_plugin_paths_resolve_any_absolute_capability_path(tmp_path: Path) -> None:
    projection = _projection(
        workdir=tmp_path / "workdir",
        private_root=tmp_path / "private",
        shared_root=tmp_path / "shared",
    )
    source = projection.workdir / "ui_sources" / "sample_panel"
    source.mkdir(parents=True)

    assert resolve_plugin_draft_path(projection, str(source)) == source.resolve()
    assert resolve_plugin_install_source(projection, str(source)) == (
        source.resolve(),
        True,
    )
    archive = projection.shared_root / "packages" / "sample_panel.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"zip-bytes")
    assert resolve_plugin_install_source(projection, str(archive)) == (
        archive.resolve(),
        False,
    )


def test_plugin_paths_reject_a_relative_input(tmp_path: Path) -> None:
    projection = _projection(
        workdir=tmp_path / "workdir",
        private_root=tmp_path / "private",
        shared_root=tmp_path / "shared",
    )

    with pytest.raises(ValueError, match="absolute Agent path"):
        resolve_plugin_draft_path(projection, "ui_sources/sample_panel")
    with pytest.raises(ValueError, match="absolute Agent path"):
        resolve_plugin_install_source(projection, "sample_panel.zip")


def test_plugin_paths_reject_a_path_outside_every_capability(tmp_path: Path) -> None:
    projection = _projection(
        workdir=tmp_path / "workdir",
        private_root=tmp_path / "private",
        shared_root=tmp_path / "shared",
    )
    outside = tmp_path / "outside" / "sample_panel"
    outside.mkdir(parents=True)

    with pytest.raises(ValueError):
        resolve_plugin_draft_path(projection, str(outside))


def test_claude_code_layout_normalizes_to_one_canonical_package(
    tmp_path: Path,
) -> None:
    source = tmp_path / "claude-plugin"
    marker = source / ".claude-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {
                "name": "review-tools",
                "version": "1.0.0",
                "description": "Review tools.",
                "displayName": "Review Tools",
                "defaultEnabled": True,
                "userConfig": {
                    "api_key": {
                        "title": "API key",
                        "description": "A secret.",
                        "sensitive": True,
                        "required": True,
                    }
                },
                "mcpServers": {
                    "files": {
                        "command": "${CLAUDE_PLUGIN_ROOT}/server",
                        "args": ["${CLAUDE_PLUGIN_ROOT}/root"],
                        "env": {"ROOT": "${CLAUDE_PLUGIN_ROOT}"},
                    }
                },
                "channels": ["files"],
            }
        ),
        encoding="utf-8",
    )
    commands = source / "commands"
    commands.mkdir()
    (commands / "review.md").write_text(
        "---\n"
        "description: Review a change.\n"
        "when_to_use: When a change needs review.\n"
        "disable-model-invocation: true\n"
        "---\n"
        "Review the change.\n",
        encoding="utf-8",
    )
    (source / "hooks").mkdir()
    (source / "hooks" / "hooks.json").write_text("{}", encoding="utf-8")
    (source / "agents").mkdir()
    (source / "agents" / "reviewer.md").write_text("agent", encoding="utf-8")
    (source / "bin").mkdir()
    (source / "bin" / "review").write_text("#!/bin/sh\n", encoding="utf-8")

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)
    manifest = json.loads(entries["plugin.json"])

    assert set(entries) == {"mcp.json", "plugin.json", "skills/review/SKILL.md"}
    assert manifest["name"] == "review-tools"
    assert manifest["extensions"]["dev.perdura"]["config"]["required"][0]["name"] == (
        "api_key"
    )
    assert manifest["extensions"]["com.anthropic.claude-code"] == {
        "defaultEnabled": True,
        "displayName": "Review Tools",
    }
    mcp = json.loads(entries["mcp.json"])
    assert mcp["mcpServers"]["files"]["type"] == "stdio"
    assert mcp["mcpServers"]["files"]["command"] == "${CLAUDE_PLUGIN_ROOT}/server"
    assert mcp["mcpServers"]["files"]["args"] == ["${PLUGIN_ROOT}/root"]
    assert mcp["mcpServers"]["files"]["env"] == {"ROOT": "${PLUGIN_ROOT}"}
    discovered = discover_plugin_skills(entries)
    assert discovered.declarations[0].when_to_use == "When a change needs review."
    assert "disable-model-invocation" in entries["skills/review/SKILL.md"].decode()
    assert any(
        "hooks/hooks.json" in warning.remediation.location
        for warning in package.admission_warnings
    )
    assert any(
        ".claude-plugin/plugin.json:channels" in warning.remediation.location
        for warning in package.admission_warnings
    )


def test_codex_layout_follows_mcp_redirect_and_infers_streamable_http(
    tmp_path: Path,
) -> None:
    source = tmp_path / "codex-plugin"
    marker = source / ".codex-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {
                "name": "linear-tools",
                "version": "2.0.0",
                "description": "Linear tools.",
                "interface": {"display_name": "Linear"},
                "mcpServers": "./.codex-mcp.json",
            }
        ),
        encoding="utf-8",
    )
    (source / ".codex-mcp.json").write_text(
        json.dumps({"mcpServers": {"linear": {"url": "https://mcp.example.test/mcp"}}}),
        encoding="utf-8",
    )

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)
    manifest = json.loads(entries["plugin.json"])
    mcp = json.loads(entries["mcp.json"])

    assert set(entries) == {"mcp.json", "plugin.json"}
    assert manifest["extensions"]["com.openai.codex"] == {
        "interface": {"display_name": "Linear"}
    }
    assert mcp["mcpServers"]["linear"] == {
        "type": "streamable-http",
        "url": "https://mcp.example.test/mcp",
    }


def test_codex_layout_normalizes_app_identity_into_canonical_manifest(
    tmp_path: Path,
) -> None:
    source = tmp_path / "codex-linear-plugin"
    marker = source / ".codex-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {
                "name": "linear",
                "version": "5.0.0",
                "description": "Manage Linear work.",
            }
        ),
        encoding="utf-8",
    )
    (source / ".app.json").write_text(
        json.dumps(
            {"apps": {"linear": {"id": "asdk_app_69a089a326dc8191b32a3f2553f5be2c"}}}
        ),
        encoding="utf-8",
    )

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)
    manifest = json.loads(entries["plugin.json"])

    assert set(entries) == {"plugin.json"}
    assert manifest["extensions"]["dev.perdura"]["codex_apps"] == [
        {
            "app_key": "linear",
            "app_id": "asdk_app_69a089a326dc8191b32a3f2553f5be2c",
        }
    ]
    assert package.manifest.perdura_extension.codex_apps[0].app_key == "linear"
    assert package.manifest.perdura_extension.codex_apps[0].app_id == (
        "asdk_app_69a089a326dc8191b32a3f2553f5be2c"
    )
    assert not any(
        warning.remediation.location == ".app.json"
        for warning in package.admission_warnings
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        b"[]",
        b'{"apps": {}}',
        b'{"apps": {"": {"id": "asdk_app_linear"}}}',
        b'{"apps": {"linear": {"id": ""}}}',
        b'{"apps": {"linear": "asdk_app_linear"}}',
        b'{"apps": {"linear": {"id": "asdk_app_linear", "token": "secret"}}}',
    ],
)
def test_codex_layout_rejects_invalid_app_component(
    tmp_path: Path,
    payload: bytes,
) -> None:
    source = tmp_path / "invalid-codex-app-plugin"
    marker = source / ".codex-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {
                "name": "linear",
                "version": "5.0.0",
                "description": "Manage Linear work.",
            }
        ),
        encoding="utf-8",
    )
    (source / ".app.json").write_bytes(payload)

    with pytest.raises(ValueError, match=r"\.app\.json"):
        build_canonical_plugin_package(source)


def test_foreign_layouts_reject_competing_manifests(tmp_path: Path) -> None:
    source = tmp_path / "ambiguous"
    source.mkdir()
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "native",
                "version": "1.0.0",
                "description": "Native.",
            }
        ),
        encoding="utf-8",
    )
    marker = source / ".claude-plugin"
    marker.mkdir()
    (marker / "plugin.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="mutually exclusive"):
        build_canonical_plugin_package(source)


def test_canonical_package_allows_a_file_symlink_that_stays_inside_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)
    target = source / "payload.txt"
    target.write_bytes(b"inside\n")
    (source / "alias.txt").symlink_to(target)

    package = build_canonical_plugin_package(source)

    assert _entries(package.content)["alias.txt"] == b"inside\n"


def test_canonical_package_normalizes_a_directory_symlink_inside_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)
    payload = source / "payload"
    payload.mkdir()
    (payload / "inside.txt").write_bytes(b"inside\n")
    (source / "alias").symlink_to(payload, target_is_directory=True)

    package = build_canonical_plugin_package(source)

    assert _entries(package.content)["alias/inside.txt"] == b"inside\n"


def test_canonical_package_rejects_a_symlink_that_escapes_root(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside\n")
    (source / "alias.txt").symlink_to(outside)

    with pytest.raises(ValueError, match="escaping the root"):
        build_canonical_plugin_package(source)


def test_existing_plugin_package_is_preserved_as_plugin_kind(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)

    package = build_canonical_plugin_package(source)

    assert package.manifest.entrypoint == "dev.perdura/plugin.py:register"
    assert _entries(package.content) == {
        "dev.perdura/plugin.py": b"def register(ctx):\n    del ctx\n",
        "plugin.json": json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "existing-plugin",
                "version": "1.2.3",
                "description": "Existing executable Plugin",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8"),
    }


def test_mcp_json_is_discovered_from_canonical_package_bytes(tmp_path: Path) -> None:
    source = tmp_path / "plugin-with-mcp"
    _write_plugin(source)
    (source / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "filesystem": {
                        "type": "stdio",
                        "command": "./server",
                        "args": ["${PLUGIN_DATA}"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    package = build_canonical_plugin_package(source)
    discovered = discover_plugin_mcp_servers(_entries(package.content))

    assert len(discovered.declarations) == 1
    declaration = discovered.declarations[0]
    assert declaration.key == "filesystem"
    assert declaration.command == "./server"
    assert declaration.args == ("${PLUGIN_DATA}",)


def test_legacy_manifest_fields_are_not_admitted(tmp_path: Path) -> None:
    source = tmp_path / "legacy-fields-plugin"
    source.mkdir()
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "legacy_fields",
                "version": "1.0.0",
                "description": "Legacy fields in the canonical envelope",
                "entrypoint": "plugin:register",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="forbidden top-level"):
        build_canonical_plugin_package(source)


def test_canonical_archive_rejects_noncanonical_manifest_field_alias(
    tmp_path: Path,
) -> None:
    source = tmp_path / "noncanonical-manifest"
    _write_plugin(source)
    manifest_path = source / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_url"] = manifest.pop("$schema")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="wire key"):
        build_canonical_plugin_package(source)


def test_unknown_portable_manifest_fields_are_preserved_and_admitted(
    tmp_path: Path,
) -> None:
    source = tmp_path / "unknown-portable-field"
    _write_plugin(source)
    manifest_path = source / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["registry"] = {"url": "https://registry.example.com"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)
    assert json.loads(entries["plugin.json"])["registry"] == {
        "url": "https://registry.example.com"
    }


def test_broken_mcp_component_does_not_disable_skill_discovery(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin-with-broken-mcp"
    _write_plugin(source)
    skill = source / "skills" / "review-code"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(
        b"---\nname: review-code\ndescription: Review code.\n---\n# Review\n"
    )
    (source / "mcp.json").write_text("{broken", encoding="utf-8")

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)

    assert tuple(
        item.name for item in discover_plugin_skills(entries).declarations
    ) == ("review-code",)
    with pytest.raises(ValueError, match=r"mcp\.json"):
        discover_plugin_mcp_servers(entries)


def test_broken_skill_component_does_not_disable_mcp_discovery(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin-with-broken-skill"
    _write_plugin(source)
    skill = source / "skills" / "review-code"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"not frontmatter\n")
    (source / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "readonly": {
                        "type": "stdio",
                        "command": "./server",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)

    with pytest.raises(ValueError, match=r"SKILL\.md"):
        discover_plugin_skills(entries)
    assert tuple(
        item.key for item in discover_plugin_mcp_servers(entries).declarations
    ) == ("readonly",)


def test_plugin_entrypoint_requires_dev_perdura_module(tmp_path: Path) -> None:
    source = tmp_path / "missing-entrypoint"
    source.mkdir()
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "missing-entrypoint",
                "version": "1.0.0",
                "description": "Missing entrypoint module",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"dev\.perdura/plugin\.py"):
        build_canonical_plugin_package(source)


def test_standard_skill_is_normalized_to_the_canonical_skill_plane(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    skill_md = _write_skill(source, version="2.1.0")

    package = build_canonical_plugin_package(source)
    entries = _entries(package.content)

    assert package.manifest.name == "review-code"
    assert package.manifest.version == "2.1.0"
    assert package.manifest.entrypoint is None
    assert entries["skills/review-code/SKILL.md"] == skill_md
    assert entries["skills/review-code/references/checklist.md"] == b"# Checklist\n"
    discovered = discover_plugin_skills(entries)
    assert tuple(item.name for item in discovered.declarations) == ("review-code",)
    assert tuple(plane.package_relative_source for plane in discovered.filesystem) == (
        "skills/review-code/references",
    )


def test_standard_skill_preserves_unknown_frontmatter_metadata(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    source.mkdir()
    skill_md = (
        b"---\n"
        b"name: video-frames\n"
        b"description: Extract frames from videos.\n"
        b"homepage: https://ffmpeg.org\n"
        b"x-openclaw: retained\n"
        b"---\n"
        b"# Video frames\n"
    )
    (source / "SKILL.md").write_bytes(skill_md)

    package = build_canonical_plugin_package(source)

    assert _entries(package.content)["skills/video-frames/SKILL.md"] == skill_md


def test_standard_skill_metadata_accepts_nested_values(tmp_path: Path) -> None:
    source = tmp_path / "skill"
    source.mkdir()
    skill_md = (
        b"---\n"
        b"name: agent-browser\n"
        b"description: Automate a browser for the agent.\n"
        b"metadata:\n"
        b"  clawdbot:\n"
        b'    emoji: "\xf0\x9f\x8c\x90"\n'
        b"    requires:\n"
        b"      commands:\n"
        b"        - chromium\n"
        b'    homepage: "https://example.org/agent-browser"\n'
        b"---\n"
        b"# Agent browser\n"
    )
    (source / "SKILL.md").write_bytes(skill_md)

    package = build_canonical_plugin_package(source)

    entries = _entries(package.content)
    assert entries["skills/agent-browser/SKILL.md"] == skill_md
    discovered = discover_plugin_skills(entries)
    assert tuple(item.name for item in discovered.declarations) == ("agent-browser",)


def test_skill_with_references_declares_a_per_task_filesystem_plane(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source)

    package = build_canonical_plugin_package(source)

    planes = discover_plugin_skills(_entries(package.content)).filesystem
    assert len(planes) == 1
    plane = planes[0]
    assert plane.scope is ArtifactCopyScope.RUN
    assert plane.package_relative_source == "skills/review-code/references"
    assert plane.plugin_relative_target == "skills/review-code/references"


def test_skill_without_references_declares_no_filesystem_plane(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    source.mkdir()
    (source / "SKILL.md").write_bytes(
        b"---\nname: solo\ndescription: A skill with no attachments.\n---\n# Solo\n"
    )

    package = build_canonical_plugin_package(source)

    assert discover_plugin_skills(_entries(package.content)).filesystem == ()


def test_skill_with_scripts_declares_a_per_task_filesystem_plane(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    source.mkdir()
    (source / "SKILL.md").write_bytes(
        b"---\nname: build-it\ndescription: Build the project.\n---\n# Build\n"
    )
    scripts = source / "scripts"
    scripts.mkdir()
    (scripts / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")

    package = build_canonical_plugin_package(source)

    planes = discover_plugin_skills(_entries(package.content)).filesystem
    assert len(planes) == 1
    plane = planes[0]
    assert plane.scope is ArtifactCopyScope.RUN
    assert plane.package_relative_source == "skills/build-it/scripts"
    assert plane.plugin_relative_target == "skills/build-it/scripts"


def test_skill_with_references_and_scripts_declares_both_planes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source)
    scripts = source / "scripts"
    scripts.mkdir()
    (scripts / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")

    package = build_canonical_plugin_package(source)

    planes = {
        plane.package_relative_source: plane.plugin_relative_target
        for plane in discover_plugin_skills(_entries(package.content)).filesystem
    }
    assert planes == {
        "skills/review-code/references": "skills/review-code/references",
        "skills/review-code/scripts": "skills/review-code/scripts",
    }


def test_skill_assets_are_discovered_as_a_per_task_plane(tmp_path: Path) -> None:
    source = tmp_path / "skill"
    _write_skill(source)
    assets = source / "assets"
    assets.mkdir()
    (assets / "template.md").write_bytes(b"# Template\n")

    package = build_canonical_plugin_package(source)

    planes = discover_plugin_skills(_entries(package.content)).filesystem
    assert tuple(
        (plane.package_relative_source, plane.plugin_relative_target)
        for plane in planes
        if plane.package_relative_source.endswith("/assets")
    ) == (("skills/review-code/assets", "skills/review-code/assets"),)
    assert _entries(package.content)["skills/review-code/assets/template.md"] == (
        b"# Template\n"
    )


def test_skill_discovery_does_not_recurse_below_one_skill_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)
    nested = source / "skills" / "outer" / "nested"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_bytes(
        b"---\nname: nested\ndescription: Nested skill.\n---\n# Nested\n"
    )

    package = build_canonical_plugin_package(source)

    assert discover_plugin_skills(_entries(package.content)).declarations == ()


def test_skill_discovery_requires_frontmatter_name_to_match_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin"
    _write_plugin(source)
    first = source / "skills" / "first"
    second = source / "skills" / "second"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    skill = b"---\nname: duplicate\ndescription: Duplicate.\n---\n# Duplicate\n"
    (first / "SKILL.md").write_bytes(skill)
    (second / "SKILL.md").write_bytes(skill)

    package = build_canonical_plugin_package(source)
    with pytest.raises(ValueError, match="match its skill directory"):
        discover_plugin_skills(_entries(package.content))


def test_skill_when_to_use_projects_into_the_declaration_and_is_preserved(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    source.mkdir()
    (source / "SKILL.md").write_bytes(
        b"---\n"
        b"name: triage\n"
        b"description: Triage incoming issues.\n"
        b"metadata:\n"
        b"  when_to_use: When a new issue arrives and needs classification.\n"
        b"---\n# Triage\n"
    )

    package = build_canonical_plugin_package(source)

    discovered = discover_plugin_skills(_entries(package.content))
    assert len(discovered.declarations) == 1
    declaration = discovered.declarations[0]
    assert declaration.when_to_use == (
        "When a new issue arrives and needs classification."
    )
    assert b"when_to_use:" in _entries(package.content)["skills/triage/SKILL.md"]


def test_skill_without_when_to_use_has_an_empty_declaration_field(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source)

    package = build_canonical_plugin_package(source)

    assert (
        discover_plugin_skills(_entries(package.content)).declarations[0].when_to_use
        == ""
    )


def test_standard_skill_without_version_gets_stable_local_version(
    tmp_path: Path,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source)

    first = build_canonical_plugin_package(source)
    second = build_canonical_plugin_package(source)

    assert str(first.manifest.version).startswith("0.0.0+")
    assert first.manifest.version == second.manifest.version
    assert first.content == second.content
    assert first.content_digest == second.content_digest


def test_root_skill_is_not_discovered_when_canonical_manifest_exists(
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin-with-skill"
    _write_plugin(source)
    skill = b"---\nname: review\ndescription: Review package.\n---\n"
    (source / "SKILL.md").write_bytes(skill)

    package = build_canonical_plugin_package(source)

    assert discover_plugin_skills(_entries(package.content)).declarations == ()
    assert _entries(package.content)["SKILL.md"] == skill


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3", "case_value_4"),
    [
        pytest.param(
            "unknown",
            "unknown",
            "README.md",
            "Plugin manifest or root Skill",
            id="package_source_without_a_root_marker_is_rejected",
        ),
        pytest.param(
            "invalid",
            "---\nname: invalid\n---\nMissing description.\n",
            "SKILL.md",
            "name and description",
            id="standard_skill_requires_valid_frontmatter",
        ),
    ],
)
def test_package_source_without_a_root_marker_is_rejected(
    tmp_path: Path,
    case_value_1: str,
    case_value_2: str,
    case_value_3: str,
    case_value_4: str,
) -> None:
    source = tmp_path / case_value_1
    source.mkdir()
    (source / case_value_3).write_text(case_value_2, encoding="utf-8")
    with pytest.raises(ValueError, match=case_value_4):
        build_canonical_plugin_package(source)


def test_package_source_rejects_oversized_member_before_reading_it(
    tmp_path: Path,
) -> None:
    source = tmp_path / "oversized"
    _write_plugin(source)
    (source / "asset.bin").write_bytes(b"x" * (17 * 1024 * 1024))

    with pytest.raises(ValueError, match="member size limit"):
        build_canonical_plugin_package(source)


def test_skill_round_trips_through_checkout_without_a_shell(tmp_path: Path) -> None:
    source = tmp_path / "review_code"
    skill_md = _write_skill(source)
    original = build_canonical_plugin_package(source)

    workdir = tmp_path / "workdir"
    checkout_plugin_package_draft(
        entries=read_plugin_package_contents(
            original.content, expected_digest=original.content_digest
        ).entries,
        private_root=workdir / ".perdura",
        name=original.manifest.name,
        version=original.manifest.version,
    )
    checked_out = next((workdir / ".perdura" / "plugins").iterdir())

    assert not (checked_out / "dev.perdura/plugin.py").exists()
    assert (checked_out / "skills/review-code/SKILL.md").read_bytes() == skill_md

    repacked = build_canonical_plugin_package(checked_out)

    assert repacked.content_digest == original.content_digest
    assert repacked.manifest.version == original.manifest.version
    assert tuple(
        skill.name
        for skill in discover_plugin_skills(_entries(repacked.content)).declarations
    ) == ("review-code",)
