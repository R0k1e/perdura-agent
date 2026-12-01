from __future__ import annotations

import argparse
import json
import re
import subprocess
import tomllib
from email.message import Message
from email.parser import BytesParser
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from stat import S_ISLNK
from tarfile import open as open_tar
from typing import Annotated, Literal
from zipfile import ZipFile

from packaging.utils import parse_wheel_filename
from pydantic import BaseModel, ConfigDict, Field

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_NAME = "python-release-manifest.json"
PUBLIC_DISTRIBUTION_PATH = REPO_ROOT / "release" / "public-distribution.json"
_RUNTIME_DISTRIBUTION = "perdura"
_DASHBOARD_NOTICES_MEMBER = "perdura/assets/dashboard/THIRD_PARTY_NOTICES.txt"
_BUILTIN_DECLARATION_MEMBER = re.compile(
    r"(?:^|/)plugins/builtin_declarations/[0-9a-f]{64}/declarations\.json$"
)


class TagPrefix(StrEnum):
    V = "v"


class ArtifactKind(StrEnum):
    WHEEL = "wheel"
    SDIST = "sdist"


class SdistFormat(StrEnum):
    TAR_GZ = "tar-gz"


class PublicDistributionConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = Field(gt=0)
    repository: str
    tag_prefix: TagPrefix
    python_manifest_asset: str
    bootstrap_script_path: str
    release_tool_path: str
    desktop_platforms: tuple[str, ...] = Field(min_length=1)


class WorkspaceProject(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    path: Path


class WheelArtifact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ArtifactKind.WHEEL]
    distribution: str
    filename: str
    size: int
    sha256: str
    wheel_tags: tuple[str, ...] = Field(min_length=1)
    metadata_version: str
    requires_dist: tuple[str, ...]
    console_scripts: tuple[str, ...]


class SdistArtifact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ArtifactKind.SDIST]
    distribution: str
    filename: str
    size: int
    sha256: str
    format: Literal[SdistFormat.TAR_GZ]
    metadata_version: str


ReleaseArtifact = Annotated[
    WheelArtifact | SdistArtifact,
    Field(discriminator="kind"),
]


class PythonReleaseManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = Field(gt=0)
    source_sha: str
    version: str
    python_version: str
    uv_version: str
    dashboard_tree_sha256: str
    artifacts: tuple[ReleaseArtifact, ...] = Field(min_length=1)


def load_public_distribution_config(
    path: Path = PUBLIC_DISTRIBUTION_PATH,
) -> PublicDistributionConfig:
    if not path.is_file():
        raise ValueError(f"{path}: public distribution config does not exist")
    config = PublicDistributionConfig.model_validate_json(
        path.read_text(encoding="utf-8")
    )
    if config.python_manifest_asset != MANIFEST_NAME:
        raise ValueError(
            f"{path}: python_manifest_asset must be {MANIFEST_NAME!r}; "
            f"received {config.python_manifest_asset!r}"
        )
    return config


def _table(payload: object, key: str, location: Path) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ValueError(
            f"{location}: expected TOML table, got {type(payload).__name__}"
        )
    normalized: dict[str, object] = {}
    for raw_key, raw_value in payload.items():
        if not isinstance(raw_key, str):
            raise ValueError(f"{location}: TOML table key must be a string")
        normalized[raw_key] = raw_value
    value = normalized.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"{location}: missing required table [{key}]")
    result: dict[str, object] = {}
    for raw_key, raw_value in value.items():
        if not isinstance(raw_key, str):
            raise ValueError(f"{location}: TOML table key must be a string")
        result[raw_key] = raw_value
    return result


def discover_workspace_projects(repo_root: Path) -> tuple[WorkspaceProject, ...]:
    root_path = repo_root / "pyproject.toml"
    root = tomllib.loads(root_path.read_text(encoding="utf-8"))
    tool = _table(root, "tool", root_path)
    uv = _table(tool, "uv", root_path)
    workspace = _table(uv, "workspace", root_path)
    members = workspace.get("members")
    if not isinstance(members, list) or not members:
        raise ValueError(f"{root_path}: [tool.uv.workspace].members must be non-empty")
    projects: list[WorkspaceProject] = []
    for raw_member in members:
        if not isinstance(raw_member, str):
            raise ValueError(f"{root_path}: workspace member must be a string")
        member = repo_root / raw_member
        manifest_path = member / "pyproject.toml"
        payload = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        project = _table(payload, "project", manifest_path)
        name = project.get("name")
        version = project.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise ValueError(
                f"{manifest_path}: project name and version must be strings"
            )
        projects.append(WorkspaceProject(name=name, version=version, path=member))
    return tuple(sorted(projects, key=lambda item: item.name))


def _archive_members(path: Path) -> tuple[str, ...]:
    if path.suffix == ".whl":
        with ZipFile(path) as archive:
            return tuple(archive.namelist())
    with open_tar(path, mode="r:gz") as archive:
        return tuple(member.name for member in archive.getmembers())


def _require_builtin_declaration_documents(
    path: Path, members: tuple[str, ...]
) -> None:
    documents = tuple(
        member for member in members if _BUILTIN_DECLARATION_MEMBER.search(member)
    )
    if not documents:
        raise ValueError(
            f"{path}: Runtime archive is missing Builtin declaration documents "
            "under plugins/builtin_declarations/<digest>/declarations.json"
        )


def _require_dashboard_notices(path: Path, members: tuple[str, ...]) -> None:
    if not any(member.endswith(_DASHBOARD_NOTICES_MEMBER) for member in members):
        raise ValueError(
            f"{path}: Runtime archive ships the Dashboard without its third-party "
            f"notices at {_DASHBOARD_NOTICES_MEMBER}"
        )


def _normalize_distribution_name(name: str) -> str:
    return name.replace("-", "_").lower()


def _distribution_for_metadata(
    name: str,
    version: str,
    projects: tuple[WorkspaceProject, ...],
    path: Path,
) -> str:
    normalized_name = _normalize_distribution_name(name)
    matches = tuple(
        project.name
        for project in projects
        if _normalize_distribution_name(project.name) == normalized_name
        and project.version == version
    )
    if len(matches) != 1:
        raise ValueError(
            f"{path}: archive metadata must identify one workspace distribution; "
            f"name={name!r}, version={version!r}, matches={matches!r}"
        )
    return matches[0]


def _verify_license_metadata(message: Message, path: Path) -> None:
    if message.get("License-Expression") != "Apache-2.0" or message.get_all(
        "License-File", []
    ) != ["LICENSE"]:
        raise ValueError(
            f"{path}: license metadata must declare Apache-2.0 and License-File: LICENSE"
        )


def _wheel_metadata(
    path: Path,
) -> tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], tuple[str, ...]]:
    with ZipFile(path) as archive:
        metadata_paths = tuple(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        if len(metadata_paths) != 1:
            raise ValueError(
                f"{path}: expected exactly one wheel METADATA file; paths={metadata_paths!r}"
            )
        message = BytesParser().parsebytes(archive.read(metadata_paths[0]))
        _verify_license_metadata(message, path)
        license_member = metadata_paths[0].removesuffix("METADATA") + "licenses/LICENSE"
        if (
            license_member not in archive.namelist()
            or S_ISLNK(archive.getinfo(license_member).external_attr >> 16)
            or archive.read(license_member) != (REPO_ROOT / "LICENSE").read_bytes()
        ):
            raise ValueError(
                f"{path}: canonical LICENSE is missing or changed at {license_member}"
            )
        name = message["Name"]
        version = message["Version"]
        if name is None or version is None:
            raise ValueError(f"{path}: wheel metadata must contain Name and Version")
        entry_point_paths = tuple(
            name
            for name in archive.namelist()
            if name.endswith(".dist-info/entry_points.txt")
        )
        console_scripts: list[str] = []
        if entry_point_paths:
            if len(entry_point_paths) != 1:
                raise ValueError(
                    f"{path}: expected at most one entry_points.txt; paths={entry_point_paths!r}"
                )
            entry_points = archive.read(entry_point_paths[0]).decode("utf-8")
            in_console_scripts = False
            for raw_line in entry_points.splitlines():
                line = raw_line.strip()
                if line == "[console_scripts]":
                    in_console_scripts = True
                    continue
                if line.startswith("["):
                    in_console_scripts = False
                    continue
                if in_console_scripts and "=" in line:
                    console_scripts.append(line)
    _, parsed_version, _, tags = parse_wheel_filename(path.name)
    if str(parsed_version) != version:
        raise ValueError(
            f"{path}: filename version {parsed_version!s} differs from metadata {version!r}"
        )
    requirements = tuple(message.get_all("Requires-Dist", []))
    return (
        name,
        version,
        tuple(sorted(str(tag) for tag in tags)),
        tuple(sorted(requirements)),
    ), tuple(sorted(console_scripts))


def _sdist_metadata(path: Path) -> tuple[str, str]:
    with open_tar(path, mode="r:gz") as archive:
        metadata_members = tuple(
            member
            for member in archive.getmembers()
            if member.isfile() and member.name.endswith("/PKG-INFO")
        )
        if len(metadata_members) != 1:
            raise ValueError(
                f"{path}: expected exactly one sdist PKG-INFO; members={metadata_members!r}"
            )
        extracted = archive.extractfile(metadata_members[0])
        if extracted is None:
            raise ValueError(f"{path}: sdist PKG-INFO cannot be read")
        message = BytesParser().parsebytes(extracted.read())
        _verify_license_metadata(message, path)
        license_name = metadata_members[0].name.removesuffix("PKG-INFO") + "LICENSE"
        license_members = tuple(
            member
            for member in archive.getmembers()
            if member.name == license_name and member.isfile()
        )
        if len(license_members) != 1:
            raise ValueError(
                f"{path}: missing regular canonical LICENSE at {license_name}"
            )
        license_stream = archive.extractfile(license_members[0])
        if (
            license_stream is None
            or license_stream.read() != (REPO_ROOT / "LICENSE").read_bytes()
        ):
            raise ValueError(
                f"{path}: canonical LICENSE bytes differ at {license_name}"
            )
    name = message["Name"]
    version = message["Version"]
    if name is None or version is None:
        raise ValueError(f"{path}: sdist metadata must contain Name and Version")
    return name, version


def _dashboard_tree_sha256() -> str:
    dashboard_root = REPO_ROOT / "apps" / "dashboard-web"
    digest = sha256()
    for path in sorted(item for item in dashboard_root.rglob("*") if item.is_file()):
        relative = path.relative_to(dashboard_root).as_posix().encode("utf-8")
        digest.update(relative)
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _tool_versions() -> tuple[str, str]:
    mise_path = REPO_ROOT / "mise.toml"
    payload = tomllib.loads(mise_path.read_text(encoding="utf-8"))
    tools = payload.get("tools")
    if not isinstance(tools, dict):
        raise ValueError(f"{mise_path}: [tools] table is missing")
    python_version = tools.get("python")
    uv_version = tools.get("uv")
    if not isinstance(python_version, str) or not isinstance(uv_version, str):
        raise ValueError(f"{mise_path}: python and uv tool versions must be strings")
    return python_version, uv_version


def _artifact_from_path(
    path: Path, projects: tuple[WorkspaceProject, ...]
) -> ReleaseArtifact:
    members = _archive_members(path)
    if len(members) != len(set(members)):
        raise ValueError(f"{path}: archive contains duplicate members")
    if path.suffix == ".whl":
        metadata, console_scripts = _wheel_metadata(path)
        name, version, tags, requirements = metadata
        distribution = _distribution_for_metadata(name, version, projects, path)
        if distribution == _RUNTIME_DISTRIBUTION:
            _require_builtin_declaration_documents(path, members)
            _require_dashboard_notices(path, members)
        return WheelArtifact(
            kind=ArtifactKind.WHEEL,
            distribution=distribution,
            filename=path.name,
            size=path.stat().st_size,
            sha256=sha256(path.read_bytes()).hexdigest(),
            wheel_tags=tags,
            metadata_version=version,
            requires_dist=requirements,
            console_scripts=console_scripts,
        )
    if path.name.endswith(".tar.gz"):
        name, version = _sdist_metadata(path)
        distribution = _distribution_for_metadata(name, version, projects, path)
        if distribution == _RUNTIME_DISTRIBUTION:
            _require_builtin_declaration_documents(path, members)
            _require_dashboard_notices(path, members)
        return SdistArtifact(
            kind=ArtifactKind.SDIST,
            distribution=distribution,
            filename=path.name,
            size=path.stat().st_size,
            sha256=sha256(path.read_bytes()).hexdigest(),
            format=SdistFormat.TAR_GZ,
            metadata_version=version,
        )
    raise ValueError(f"{path}: unclassified Python release artifact")


def create_manifest(output_dir: Path, source_sha: str) -> PythonReleaseManifest:
    projects = discover_workspace_projects(REPO_ROOT)
    versions = {project.version for project in projects}
    if len(versions) != 1:
        raise ValueError(f"workspace versions differ: {sorted(versions)}")
    artifacts: list[ReleaseArtifact] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(output_dir.iterdir()):
        if path.name == MANIFEST_NAME:
            continue
        artifact = _artifact_from_path(path, projects)
        identity = (artifact.distribution, artifact.kind)
        if identity in seen:
            raise ValueError(f"{path}: duplicate artifact for {identity}")
        seen.add(identity)
        artifacts.append(artifact)
    expected = {(project.name, kind) for project in projects for kind in ArtifactKind}
    if seen != expected:
        raise ValueError(
            f"{output_dir}: artifact set mismatch; missing={sorted(expected - seen)} extra={sorted(seen - expected)}"
        )
    python_version, uv_version = _tool_versions()
    return PythonReleaseManifest(
        schema_version=1,
        source_sha=source_sha,
        version=next(iter(versions)),
        python_version=python_version,
        uv_version=uv_version,
        dashboard_tree_sha256=_dashboard_tree_sha256(),
        artifacts=tuple(sorted(artifacts, key=lambda item: item.filename)),
    )


def verify_artifact_bundle(
    artifact_dir: Path, manifest_path: Path, expected_sha: str
) -> PythonReleaseManifest:
    manifest = PythonReleaseManifest.model_validate_json(
        manifest_path.read_text(encoding="utf-8")
    )
    public_config = load_public_distribution_config()
    if manifest_path.name != public_config.python_manifest_asset:
        raise ValueError(
            f"{manifest_path}: manifest asset name differs from public distribution config"
        )
    if manifest.source_sha != expected_sha:
        raise ValueError(
            f"{manifest_path}: source SHA {manifest.source_sha!r} does not match expected {expected_sha!r}"
        )
    for artifact in manifest.artifacts:
        path = artifact_dir / artifact.filename
        if not path.is_file():
            raise ValueError(f"{manifest_path}: missing declared artifact {path}")
        digest = sha256(path.read_bytes()).hexdigest()
        if path.stat().st_size != artifact.size or digest != artifact.sha256:
            raise ValueError(f"{path}: size or SHA-256 differs from manifest")
        actual_artifact = _artifact_from_path(
            path, discover_workspace_projects(REPO_ROOT)
        )
        if actual_artifact != artifact:
            raise ValueError(f"{path}: archive metadata differs from manifest")
        if artifact.metadata_version != manifest.version:
            raise ValueError(
                f"{path}: metadata version {artifact.metadata_version!r} differs from manifest {manifest.version!r}"
            )
    declared = {artifact.filename for artifact in manifest.artifacts} | {
        manifest_path.name
    }
    actual = {path.name for path in artifact_dir.iterdir() if path.is_file()}
    if actual != declared:
        raise ValueError(
            f"{artifact_dir}: unclassified artifact set {sorted(actual - declared)}"
        )
    return manifest


def build(output_dir: Path, source_sha: str) -> None:
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"{output_dir}: output directory must be absent or empty")
    output_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["npm", "ci"], cwd=REPO_ROOT, check=True)
    subprocess.run(
        ["npm", "--workspace", "perdura-dashboard-web", "run", "build"],
        cwd=REPO_ROOT,
        check=True,
    )
    subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "-m",
            "perdura.infra.plugin.builtin_declaration_documents",
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    for project in discover_workspace_projects(REPO_ROOT):
        subprocess.run(
            [
                "uv",
                "build",
                "--package",
                project.name,
                "--wheel",
                "--out-dir",
                str(output_dir),
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        subprocess.run(
            [
                "uv",
                "build",
                "--package",
                project.name,
                "--sdist",
                "--out-dir",
                str(output_dir),
            ],
            cwd=REPO_ROOT,
            check=True,
        )
    uv_build_marker = output_dir / ".gitignore"
    if uv_build_marker.is_file():
        uv_build_marker.unlink()
    manifest = create_manifest(output_dir, source_sha)
    manifest_path = output_dir / MANIFEST_NAME
    manifest_path.write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    verify_artifact_bundle(output_dir, manifest_path, source_sha)


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("list-projects")
    subparsers.add_parser("public-config")
    build_parser = subparsers.add_parser("build")
    build_parser.add_argument("--output-dir", type=Path, required=True)
    build_parser.add_argument("--source-sha", required=True)
    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--artifact-dir", type=Path, required=True)
    verify_parser.add_argument("--manifest", type=Path, required=True)
    verify_parser.add_argument("--expected-sha", required=True)
    args = parser.parse_args()
    if args.command == "list-projects":
        print(
            json.dumps(
                [
                    {"name": project.name, "version": project.version}
                    for project in discover_workspace_projects(REPO_ROOT)
                ],
                sort_keys=True,
            )
        )
        return
    if args.command == "public-config":
        print(load_public_distribution_config().model_dump_json())
        return
    if args.command == "build":
        build(args.output_dir, args.source_sha)
        return
    verify_artifact_bundle(args.artifact_dir, args.manifest, args.expected_sha)


if __name__ == "__main__":
    main()
