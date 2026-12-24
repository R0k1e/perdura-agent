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
