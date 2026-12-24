"""Shipped Builtin declaration documents cover every current digest."""

from __future__ import annotations

import importlib.util
import io
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    ValidationTarget,
)
from perdura.infra.plugin import builtin_declaration_documents
from perdura.infra.plugin.builtin_declaration_documents import (
    write_builtin_declaration_documents,
)
from perdura.infra.plugin.declaration_store import (
    declaration_key,
    declaration_source_digest,
    shipped_declaration_documents_root,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.primitive.identities import PluginContentDigest

_WHEEL_FORCE_INCLUDE = "src/perdura/plugins/builtin_declarations"
_WHEEL_EXCLUDE = "src/perdura/plugins/builtin_declarations/**"
_PACKAGE_PYPROJECT = Path(__file__).resolve().parents[4] / "pyproject.toml"
_PYTHON_RELEASE = (
    Path(__file__).resolve().parents[6] / ".github/ci/release/python_release.py"
)
_DIGEST = "a" * 64
_WHEEL_MEMBER = f"perdura/plugins/builtin_declarations/{_DIGEST}/declarations.json"
_SDIST_MEMBER = f"perdura-0.1.0/src/perdura/plugins/builtin_declarations/{_DIGEST}/declarations.json"


def test_every_builtin_digest_has_a_matching_shipped_document() -> None:
    packages = canonical_builtin_plugin_packages()
    root = shipped_declaration_documents_root()
    assert packages
    assert root.is_dir(), (
        "Builtin declaration documents are a build output; "
        "run `uv run python -m perdura.infra.plugin.builtin_declaration_documents`"
    )
    for package in packages:
        key = declaration_key(package.content_digest)
        path = root / key / "declarations.json"
        document = decode_plugin_declaration_document(path.read_bytes())
        assert document.content_digest == package.content_digest


def test_shipped_documents_have_identical_bytes_across_process_hash_seeds(
    tmp_path: Path,
) -> None:
    original = shipped_declaration_documents_root()
    outputs: list[dict[str, bytes]] = []
    for seed in ("1", "2"):
        destination = tmp_path / seed
        shutil.copytree(original, destination)
        completed = subprocess.run(  # noqa: S603 -- fixed interpreter and program
            (
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; "
                "from perdura.infra.plugin.builtin_declaration_documents "
                "import write_builtin_declaration_documents; "
                "write_builtin_declaration_documents(destination=Path(sys.argv[1]))",
                str(destination),
            ),
            env=subprocess_environment(PYTHONHASHSEED=seed),
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(
            {
                str(path.relative_to(destination)): path.read_bytes()
                for path in destination.glob("*/declarations.json")
            }
        )
    assert outputs[0]
    assert outputs[0] == outputs[1]
    for relative, encoded in outputs[0].items():
        assert decode_plugin_declaration_document(
            encoded
        ) == decode_plugin_declaration_document((original / relative).read_bytes())


def test_wheel_and_sdist_force_include_builtin_declaration_documents() -> None:
    payload = tomllib.loads(_PACKAGE_PYPROJECT.read_text(encoding="utf-8"))
    targets = payload["tool"]["hatch"]["build"]["targets"]
    assert (
        targets["wheel"]["force-include"][_WHEEL_FORCE_INCLUDE] == _WHEEL_FORCE_INCLUDE
    )
    assert (
        targets["sdist"]["force-include"][_WHEEL_FORCE_INCLUDE] == _WHEEL_FORCE_INCLUDE
    )
    assert _WHEEL_EXCLUDE in targets["wheel"]["exclude"]
    assert _WHEEL_EXCLUDE in targets["sdist"]["exclude"]


@pytest.mark.parametrize("missing_kind", ["wheel", "sdist"])
def test_python_release_requires_declaration_members_in_a_runtime_archive(
    tmp_path: Path, missing_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location("python_release", _PYTHON_RELEASE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load python_release from {_PYTHON_RELEASE}")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    root = _PYTHON_RELEASE.parents[3]
    projects = module.discover_workspace_projects(root)
    license_bytes = (root / "LICENSE").read_bytes()
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "mise.toml", "LICENSE"):
        shutil.copyfile(root / name, source / name)
    for project in projects:
        target = source / project.path.relative_to(root)
        target.mkdir(parents=True)
        shutil.copyfile(project.path / "pyproject.toml", target / "pyproject.toml")
    dashboard = source / "apps/dashboard-web"
    dashboard.mkdir(parents=True)
    (dashboard / "index.html").write_text("Fixture dashboard")
    monkeypatch.setattr(module, "REPO_ROOT", source)
    output = tmp_path / "artifacts"
    output.mkdir()

    def build(include_documents: bool) -> None:
        for project in projects:
            normalized = project.name.replace("-", "_")
            base = f"{normalized}-{project.version}"
            metadata = (
                f"Metadata-Version: 2.4\nName: {project.name}\nVersion: {project.version}\nLicense-Expression: Apache-2.0\nLicense-File: LICENSE\n\n"
            ).encode()
            info = base + ".dist-info/"
            members = {
                info + "METADATA": metadata,
                info + "licenses/LICENSE": license_bytes,
            }
            if project.name == "perdura":
                members["perdura/assets/dashboard/THIRD_PARTY_NOTICES.txt"] = b"notices"
                if include_documents or missing_kind != "wheel":
                    members[_WHEEL_MEMBER] = b"{}"
            with ZipFile(output / (base + "-py3-none-any.whl"), "w") as archive:
                for name, data in members.items():
                    archive.writestr(name, data)
            members = {base + "/PKG-INFO": metadata, base + "/LICENSE": license_bytes}
            if project.name == "perdura":
                members[
                    base + "/src/perdura/assets/dashboard/THIRD_PARTY_NOTICES.txt"
                ] = b"notices"
                if include_documents or missing_kind != "sdist":
                    members[
                        base
                        + f"/src/perdura/plugins/builtin_declarations/{_DIGEST}/declarations.json"
                    ] = b"{}"
            with tarfile.open(output / (base + ".tar.gz"), "w:gz") as archive:
                for name, data in members.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))

    build(False)
    with pytest.raises(ValueError):
        module.create_manifest(output, "a" * 40)
    build(True)
    manifest = module.create_manifest(output, "a" * 40)
    assert len(manifest.artifacts) == 2 * len(projects)


def test_a_changed_generator_source_regenerates_and_unchanged_sources_reuse(
    tmp_path: Path,
) -> None:
    abi_copy = tmp_path / "abi"
    abi_copy.mkdir()
    description = abi_copy / "visible_handles.py"
    description.write_text('REPLY = "Send a reply."\n', encoding="utf-8")
    packages = canonical_builtin_plugin_packages()[:1]
    destination = tmp_path / "documents"

    first_sources = declaration_source_digest((abi_copy,))
    assert first_sources == declaration_source_digest((abi_copy,))
    write_builtin_declaration_documents(destination, packages, first_sources)
    first = destination / declaration_key(packages[0].content_digest, first_sources)
    stamp = (first / "declarations.json").stat().st_mtime_ns

    write_builtin_declaration_documents(destination, packages, first_sources)
    assert (first / "declarations.json").stat().st_mtime_ns == stamp

    description.write_text('REPLY = "Send a reply to the sender."\n', encoding="utf-8")
    second_sources = declaration_source_digest((abi_copy,))
    assert second_sources != first_sources
    write_builtin_declaration_documents(destination, packages, second_sources)
    second = destination / declaration_key(packages[0].content_digest, second_sources)
    assert second != first
    assert (second / "declarations.json").is_file()
    assert not first.exists()


def test_documents_written_without_a_declared_package_are_written_again_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source installer writes them before any optional package is there."""
    (browser,) = (
        package
        for package in canonical_builtin_plugin_packages()
        if package.manifest.name == "tool-browser"
    )
    destination = tmp_path / "documents"
    written: list[str] = []

    def declare(target: ValidationTarget, *, content_digest: PluginContentDigest):
        written.append(target.plugin_dir.name)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    monkeypatch.setattr(
        builtin_declaration_documents, "validate_plugin_declaration_shape", declare
    )
    with monkeypatch.context() as absent:
        absent.setattr(
            builtin_declaration_documents,
            "check_python_dependencies",
            lambda manifest: ("missing",),
        )
        write_builtin_declaration_documents(destination, (browser,), "sources")
    complete = destination / declaration_key(browser.content_digest, "sources")
    assert not complete.exists()

    write_builtin_declaration_documents(destination, (browser,), "sources")
    assert [child.name for child in destination.iterdir()] == [complete.name]
    assert len(written) == 2
