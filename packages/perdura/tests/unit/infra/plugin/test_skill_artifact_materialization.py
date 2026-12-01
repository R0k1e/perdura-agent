"""A SKILL package's references plane materializes like any plugin filesystem plane.

Skill packaging injects a per-task ``references`` filesystem plane, whose Run
copy lands at ``skills/<package>/<skill>/``. At runtime the binding-driven plugin provisioner
materializes it through ``materialize_pinned_plugin_artifacts``; there is no
skill-specific materializer.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from helpers.directory_storage_owner import directory_storage_guard
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.package_archive import build_canonical_plugin_package


def _write_skill(root: Path, *, with_references: bool) -> None:
    root.mkdir()
    (root / "SKILL.md").write_bytes(
        b"---\nname: review-code\ndescription: Review the change.\n---\n# Review\n"
    )
    if with_references:
        references = root / "references"
        references.mkdir()
        (references / "rules.md").write_bytes(b"# Rules\nInspect everything.\n")


def _materialize_skill(
    source: Path, private_root: Path, request: pytest.FixtureRequest
) -> None:
    package = build_canonical_plugin_package(source)
    binding = PinnedPluginArtifactBinding(
        name=package.manifest.name,
        version=package.manifest.version,
        content_digest=package.content_digest,
        manifest=package.manifest,
    )
    materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(source.parent, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=private_root,
        marker_root=private_root.parent / "runtime",
    )


def test_active_skill_references_materialize_into_the_private_skills_root(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source, with_references=True)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    _materialize_skill(source, workdir / ".perdura", request=request)

    rules = workdir / ".perdura/skills/review-code/review-code/references/rules.md"
    assert rules.read_bytes() == b"# Rules\nInspect everything.\n"


def test_materialized_skill_references_remain_host_writable(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    source = tmp_path / "skill"
    _write_skill(source, with_references=True)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    _materialize_skill(source, workdir / ".perdura", request=request)

    rules = workdir / ".perdura/skills/review-code/review-code/references/rules.md"
    mode = rules.stat().st_mode
    assert mode & stat.S_IWUSR
    # The private Plugin owner can update its own materialized data in place.
    rules.write_bytes(b"# Rules\nlocally edited\n")
    assert rules.read_bytes() == b"# Rules\nlocally edited\n"
    os.remove(rules)
    assert not rules.exists()


def test_active_skill_reference_materialization_is_idempotent(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    source = tmp_path / "skill"
    _write_skill(source, with_references=True)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    _materialize_skill(source, workdir / ".perdura", request=request)
    rules = workdir / ".perdura/skills/review-code/review-code/references/rules.md"
    first_mtime = rules.stat().st_mtime_ns

    _materialize_skill(source, workdir / ".perdura", request=request)

    assert rules.stat().st_mtime_ns == first_mtime


def test_skill_without_references_materializes_no_attachment_dir(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    source = tmp_path / "skill"
    _write_skill(source, with_references=False)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    _materialize_skill(source, workdir, request=request)

    assert not (workdir / ".perdura/skills/review-code").exists()


def test_multiple_skill_planes_keep_their_own_filesystem_namespace(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "plugin.json").write_text(
        '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        '"name":"skills-plugin","version":"1.0.0",'
        '"description":"Two skills.","extensions":{"dev.perdura":{"abi":1}}}',
        encoding="utf-8",
    )
    for name, content in (
        ("first", b"first\n"),
        ("second", b"second\n"),
    ):
        skill = source / "skills" / name
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(
            f"---\nname: {name}\ndescription: {name} skill.\n---\n".encode()
        )
        (skill / "references" / "rules.md").write_bytes(content)

    _materialize_skill(source, tmp_path / "workdir" / ".perdura", request=request)

    assert (
        tmp_path / "workdir/.perdura/skills/skills-plugin/first/references/rules.md"
    ).read_bytes() == b"first\n"
    assert (
        tmp_path / "workdir/.perdura/skills/skills-plugin/second/references/rules.md"
    ).read_bytes() == b"second\n"
