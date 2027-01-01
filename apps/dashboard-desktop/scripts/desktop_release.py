"""Version and asset authority for a release.

``packages/perdura/pyproject.toml`` states the release version. This tool
carries it to every other place that repeats it: the other workspace packages,
the exact versions they require of each other, and the desktop app's Cargo and
Tauri manifests. It also names the one asset each desktop platform in
``release/public-distribution.json`` produces.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

SCRIPT_PATH = Path(__file__).resolve()
TAURI_ROOT = SCRIPT_PATH.parent.parent
REPO_ROOT = TAURI_ROOT.parents[1]
WORKSPACE_PATH = REPO_ROOT / "pyproject.toml"
PYPROJECT_PATH = REPO_ROOT / "packages/perdura/pyproject.toml"
CARGO_TOML_PATH = TAURI_ROOT / "src-tauri/Cargo.toml"
TAURI_CONF_PATH = TAURI_ROOT / "src-tauri/tauri.conf.json"
PUBLIC_DISTRIBUTION_PATH = REPO_ROOT / "release/public-distribution.json"
BUNDLE_ROOT = "src-tauri/target/release/bundle"

# The file each desktop platform's release build uploads, relative to the
# Tauri bundle root, as a template over the product name and version.
DESKTOP_ASSETS: dict[str, str] = {
    "macos-arm64": "dmg/{product}_{version}_aarch64.dmg",
}


def read_pyproject_version() -> str:
    payload = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    return str(payload["project"]["version"])


def read_workspace_projects() -> dict[Path, dict[str, object]]:
    """The ``[project]`` table of every workspace package, by its manifest."""

    workspace = tomllib.loads(WORKSPACE_PATH.read_text(encoding="utf-8"))
    manifests = [
        REPO_ROOT / member / "pyproject.toml"
        for member in workspace["tool"]["uv"]["workspace"]["members"]
    ]
    return {
        path: tomllib.loads(path.read_text(encoding="utf-8"))["project"]
        for path in manifests
    }


def read_workspace_requirements(
    projects: dict[Path, dict[str, object]],
) -> list[tuple[Path, str]]:
    """Each requirement, as written, that one workspace package has of another."""

    names = {canonicalize_name(str(project["name"])) for project in projects.values()}
    requirements: list[tuple[Path, str]] = []
    for path, project in projects.items():
        dependencies = project.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ValueError(f"{path}: [project].dependencies must be a list")
        requirements.extend(
            (path, str(written))
            for written in dependencies
            if canonicalize_name(Requirement(str(written)).name) in names
        )
    return requirements


def requirement_at(written: str, version: str) -> str:
    requirement = Requirement(written)
    requirement.specifier = SpecifierSet(f"=={version}")
    return str(requirement)


def read_cargo_version() -> str:
    payload = tomllib.loads(CARGO_TOML_PATH.read_text(encoding="utf-8"))
    return str(payload["package"]["version"])


def read_tauri_config() -> dict[str, object]:
    payload = json.loads(TAURI_CONF_PATH.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{TAURI_CONF_PATH}: expected a JSON object")
    return payload


def read_desktop_platforms() -> tuple[str, ...]:
    payload = json.loads(PUBLIC_DISTRIBUTION_PATH.read_text(encoding="utf-8"))
    platforms = payload.get("desktop_platforms") if isinstance(payload, dict) else None
    if not isinstance(platforms, list) or not platforms:
        raise ValueError(
            f"{PUBLIC_DISTRIBUTION_PATH}: desktop_platforms must be a non-empty list"
        )
    unknown = [item for item in platforms if item not in DESKTOP_ASSETS]
    if unknown:
        raise ValueError(
            f"{PUBLIC_DISTRIBUTION_PATH}: no release asset is defined for "
            f"desktop platform(s) {unknown!r}"
        )
    return tuple(str(item) for item in platforms)


def verify_versions(tag: str | None) -> int:
    authoritative_version = read_pyproject_version()
    checks = {
        "pyproject": authoritative_version,
        "cargo": read_cargo_version(),
        "tauri.conf": str(read_tauri_config()["version"]),
    }
    projects = read_workspace_projects()
    checks |= {
        str(path.relative_to(REPO_ROOT)): str(project["version"])
        for path, project in projects.items()
    }
    mismatches = [
        f"{name}={value}"
        for name, value in checks.items()
        if value != authoritative_version
    ]
    mismatches.extend(
        f"{path.relative_to(REPO_ROOT)} requires {written}"
        for path, written in read_workspace_requirements(projects)
        if Requirement(written)
        != Requirement(requirement_at(written, authoritative_version))
    )
    if tag is not None:
        normalized_tag = tag[1:] if tag.startswith("v") else tag
        if normalized_tag != authoritative_version:
            mismatches.append(f"tag={tag}")
    if mismatches:
        print(
            "Release version drift: "
            f"authoritative={authoritative_version}; {'; '.join(mismatches)}",
            file=sys.stderr,
        )
        return 1
    print(authoritative_version)
    return 0


def write_table_version(path: Path, table: str, version: str) -> None:
    """Replace the version of one manifest's ``[table]``, and nothing else."""

    lines = path.read_text(encoding="utf-8").splitlines()
    current_table = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            current_table = stripped
        elif current_table == f"[{table}]" and stripped.startswith("version = "):
            lines[index] = f'version = "{version}"'
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return
    raise ValueError(f"{path}: missing [{table}].version")


def sync_versions() -> int:
    authoritative_version = read_pyproject_version()
    write_table_version(CARGO_TOML_PATH, "package", authoritative_version)
    projects = read_workspace_projects()
    for path in projects:
        write_table_version(path, "project", authoritative_version)
    for path, written in read_workspace_requirements(projects):
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                f'"{written}"',
                f'"{requirement_at(written, authoritative_version)}"',
                1,
            ),
            encoding="utf-8",
        )

    tauri_text = TAURI_CONF_PATH.read_text(encoding="utf-8")
    current_version = str(read_tauri_config()["version"])
    TAURI_CONF_PATH.write_text(
        tauri_text.replace(
            f'"version": "{current_version}"',
            f'"version": "{authoritative_version}"',
            1,
        ),
        encoding="utf-8",
    )
    print(authoritative_version)
    return 0


def expected_artifacts() -> dict[str, str]:
    version = read_pyproject_version()
    product = str(read_tauri_config()["productName"])
    return {
        platform: f"{BUNDLE_ROOT}/"
        + DESKTOP_ASSETS[platform].format(product=product, version=version)
        for platform in read_desktop_platforms()
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Version and asset authority for a release."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("print-version")
    subparsers.add_parser("sync-version")
    verify_parser = subparsers.add_parser("verify-version")
    verify_parser.add_argument("--tag", default=None)
    subparsers.add_parser("expected-artifacts")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "print-version":
        print(read_pyproject_version())
        return 0
    if args.command == "sync-version":
        return sync_versions()
    if args.command == "verify-version":
        return verify_versions(args.tag)
    if args.command == "expected-artifacts":
        print(json.dumps(expected_artifacts(), sort_keys=True))
        return 0
    parser.error(f"unhandled command {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
