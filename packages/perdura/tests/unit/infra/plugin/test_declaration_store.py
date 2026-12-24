"""A digest has one persisted admission result and one in-flight producer."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
)
from perdura.infra.plugin.declaration_store import (
    PluginDeclarationStore,
    declaration_key,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.primitive.identities import PluginContentDigest

_MANIFEST = PluginManifest.model_validate(
    {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "stored",
        "version": "1.0.0",
        "description": "Declaration store fixture",
        "extensions": {"dev.perdura": {"abi": 1}},
    }
)


def test_concurrent_admission_persists_one_complete_document(tmp_path: Path) -> None:
    started, release = Event(), Event()
    calls = []
    digest = PluginContentDigest("a" * 64)

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append(plugin_dir)
        started.set()
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("Admission producer was not released")
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate)
        with ThreadPoolExecutor(max_workers=12) as threads:
            attempts = [
                threads.submit(
                    store.validate_declarations,
                    tmp_path,
                    _MANIFEST,
                    content_digest=digest,
                )
                for _ in range(12)
            ]
            if not started.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("Admission producer did not enter")
            release.set()
            results = [
                attempt.result(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                for attempt in attempts
            ]
        assert len(calls) == 1
        assert all(result.declarations == results[0].declarations for result in results)
        persisted = (
            store.root / declaration_key(digest) / "declarations.json"
        ).read_bytes()
    with InstanceCache.open(
        tmp_path / "cache", keep={"plugin-declarations": (declaration_key(digest),)}
    ) as cache:
        store = PluginDeclarationStore(cache, validator=validate)
        result = store.validate_declarations(tmp_path, _MANIFEST, content_digest=digest)
        assert result.declarations == results[0].declarations
        assert (
            store.root / declaration_key(digest) / "declarations.json"
        ).read_bytes() == persisted
    assert len(calls) == 1


def test_wrong_digest_from_producer_is_not_cached(tmp_path: Path) -> None:
    digest = PluginContentDigest("d" * 64)
    attempts = 0

    def validate(plugin_dir, manifest, *, content_digest):
        nonlocal attempts
        attempts += 1
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(
                content_digest=(
                    PluginContentDigest("e" * 64) if attempts == 1 else content_digest
                )
            )
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate)
        target = tmp_path
        with pytest.raises(ValueError, match="another digest"):
            store.validate_declarations(target, _MANIFEST, content_digest=digest)
        assert not (store.root / declaration_key(digest) / "declarations.json").exists()
        assert (
            store.validate_declarations(
                target, _MANIFEST, content_digest=digest
            ).declarations.content_digest
            == digest
        )
    assert attempts == 2


def test_shipped_document_is_used_without_admission_or_a_copy(tmp_path: Path) -> None:
    digest = PluginContentDigest("a" * 64)
    shipped = tmp_path / "shipped"
    document = PluginDeclarationDocument(content_digest=digest)
    (shipped / declaration_key(digest)).mkdir(parents=True)
    (shipped / declaration_key(digest) / "declarations.json").write_text(
        document.model_dump_json(), encoding="utf-8"
    )
    calls = []

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append((plugin_dir, content_digest))
        raise AssertionError("Admission must not run for a matching shipped document")

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shipped_root=shipped)
        result = store.validate_declarations(tmp_path, _MANIFEST, content_digest=digest)
        assert result.declarations == document
        assert not (store.root / declaration_key(digest)).exists()
    assert calls == []


def test_mismatched_shipped_document_still_admits(tmp_path: Path) -> None:
    digest = PluginContentDigest("e" * 64)
    shipped = tmp_path / "shipped"
    (shipped / declaration_key(digest)).mkdir(parents=True)
    (shipped / declaration_key(digest) / "declarations.json").write_text(
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("b" * 64)
        ).model_dump_json(),
        encoding="utf-8",
    )
    calls = []

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append(content_digest)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shipped_root=shipped)
        result = store.validate_declarations(tmp_path, _MANIFEST, content_digest=digest)
        assert result.declarations.content_digest == digest
    assert calls == [digest]
    untouched = decode_plugin_declaration_document(
        (shipped / declaration_key(digest) / "declarations.json").read_bytes()
    )
    assert untouched.content_digest == PluginContentDigest("b" * 64)


def test_missing_shipped_document_admits_without_writing_the_shipped_root(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("d" * 64)
    shipped = tmp_path / "shipped"
    shipped.mkdir()

    def validate(plugin_dir, manifest, *, content_digest):
        del plugin_dir, manifest
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shipped_root=shipped)
        result = store.validate_declarations(tmp_path, _MANIFEST, content_digest=digest)
        assert result.declarations.content_digest == digest
    assert list(shipped.iterdir()) == []


def test_mismatched_document_is_regenerated_once(tmp_path: Path) -> None:
    digest = PluginContentDigest("c" * 64)
    entry = tmp_path / "cache" / "plugin-declarations" / declaration_key(digest)
    entry.mkdir(parents=True)
    (entry / "declarations.json").write_text(
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("b" * 64)
        ).model_dump_json()
    )
    calls = []

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append(plugin_dir)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(
        tmp_path / "cache", keep={"plugin-declarations": (declaration_key(digest),)}
    ) as cache:
        store = PluginDeclarationStore(cache, validator=validate)
        for _ in range(2):
            result = store.validate_declarations(
                tmp_path, _MANIFEST, content_digest=digest
            )
            assert result.declarations.content_digest == digest
    assert len(calls) == 1


def test_the_declaration_key_changes_with_the_format_revision() -> None:
    digest = PluginContentDigest("6" * 64)

    assert declaration_key(digest, "sources") != declaration_key(
        digest, "sources", format_revision=2
    )


def _install_the_optional_package(site: Path) -> None:
    metadata = site / "perdura_optional_probe-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: perdura-optional-probe\nVersion: 1.0\n",
        encoding="utf-8",
    )
    (site / "perdura_optional_probe.py").write_text("", encoding="utf-8")


def _manifest_with_an_optional_package() -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "optional-package",
            "version": "0.1.0",
            "description": "Reads signatures from a package it declares.",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "python_dependencies": [
                        {
                            "package": "perdura-optional-probe",
                            "import": "perdura_optional_probe",
                            "version": "==1.0",
                            "optional": True,
                        }
                    ],
                }
            },
        }
    )


def test_a_document_written_without_a_declared_package_ends_when_it_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = PluginContentDigest("7c" * 32)
    manifest = _manifest_with_an_optional_package()
    calls = []

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append(plugin_dir)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    def reopened() -> None:
        kept = tuple(
            declaration_key(digest, without_dependencies=absent)
            for absent in (True, False)
        )
        with InstanceCache.open(
            tmp_path / "cache", keep={"plugin-declarations": kept}
        ) as cache:
            store = PluginDeclarationStore(cache, validator=validate)
            assert store.validate_declarations(
                tmp_path, manifest, content_digest=digest
            ).declarations

    site = tmp_path / "site"
    _install_the_optional_package(site)
    reopened()
    reopened()
    assert len(calls) == 1
    with monkeypatch.context() as installed:
        installed.syspath_prepend(str(site))
        reopened()
        assert len(calls) == 2
    # The complete document also serves where the package is missing.
    reopened()
    assert len(calls) == 2


def test_a_package_installed_while_the_store_is_open_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shipped document without the package does not outlive its installation."""
    digest = PluginContentDigest("7d" * 32)
    manifest = _manifest_with_an_optional_package()
    shipped = tmp_path / "shipped"
    entry = shipped / declaration_key(digest, without_dependencies=True)
    entry.mkdir(parents=True)
    (entry / "declarations.json").write_text(
        PluginDeclarationDocument(content_digest=digest).model_dump_json(),
        encoding="utf-8",
    )
    calls = []

    def validate(plugin_dir, manifest, *, content_digest):
        calls.append(plugin_dir)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    site = tmp_path / "site"
    _install_the_optional_package(site)
    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shipped_root=shipped)
        assert store.validate_declarations(tmp_path, manifest, content_digest=digest)
        assert store.shipped_declarations(manifest, digest).content_digest == digest
        assert calls == []
        monkeypatch.syspath_prepend(str(site))
        assert store.validate_declarations(tmp_path, manifest, content_digest=digest)
        assert len(calls) == 1
