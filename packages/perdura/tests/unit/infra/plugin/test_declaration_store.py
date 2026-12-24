"""A digest has one persisted admission result and one in-flight producer."""

import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from helpers.declaration_admission_worker import admit_declaration
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    ValidationTarget,
)
from perdura.infra.plugin.declaration_store import (
    DeclarationSource,
    PluginDeclarationStore,
    declaration_key,
)
from perdura.infra.plugin.user_declaration_cache import UserDeclarationCache
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.primitive.identities import PluginContentDigest


def test_concurrent_admission_persists_one_complete_document(tmp_path: Path) -> None:
    started, release = Event(), Event()
    calls = []
    digest = PluginContentDigest("a" * 64)

    def validate(target, *, content_digest):
        calls.append(target)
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
                    ValidationTarget(plugin_dir=tmp_path),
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
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert result.declarations == results[0].declarations
        assert (
            store.root / declaration_key(digest) / "declarations.json"
        ).read_bytes() == persisted
    assert len(calls) == 1


def test_wrong_digest_from_producer_is_not_cached(tmp_path: Path) -> None:
    digest = PluginContentDigest("d" * 64)
    attempts = 0

    def validate(target, *, content_digest):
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
        target = ValidationTarget(plugin_dir=tmp_path)
        with pytest.raises(ValueError, match="another digest"):
            store.validate_declarations(target, content_digest=digest)
        assert not (store.root / declaration_key(digest) / "declarations.json").exists()
        assert (
            store.validate_declarations(
                target, content_digest=digest
            ).declarations.content_digest
            == digest
        )
    assert attempts == 2


def test_shipped_document_is_used_without_admission(tmp_path: Path) -> None:
    digest = PluginContentDigest("a" * 64)
    shared = tmp_path / "shipped"
    document = PluginDeclarationDocument(content_digest=digest)
    (shared / declaration_key(digest)).mkdir(parents=True)
    (shared / declaration_key(digest) / "declarations.json").write_text(
        document.model_dump_json(), encoding="utf-8"
    )
    calls = []

    def validate(target, *, content_digest):
        calls.append((target, content_digest))
        raise AssertionError("Admission must not run for a matching shipped document")

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shared_root=shared)
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert result.declarations == document
        persisted = (
            store.root / declaration_key(digest) / "declarations.json"
        ).read_bytes()
    assert calls == []
    assert persisted == document.model_dump_json().encode("utf-8")


def test_mismatched_shipped_document_still_admits(tmp_path: Path) -> None:
    digest = PluginContentDigest("e" * 64)
    shared = tmp_path / "shipped"
    (shared / declaration_key(digest)).mkdir(parents=True)
    (shared / declaration_key(digest) / "declarations.json").write_text(
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("b" * 64)
        ).model_dump_json(),
        encoding="utf-8",
    )
    calls = []

    def validate(target, *, content_digest):
        calls.append(content_digest)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shared_root=shared)
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert result.declarations.content_digest == digest
    assert calls == [digest]
    shipped = decode_plugin_declaration_document(
        (shared / declaration_key(digest) / "declarations.json").read_bytes()
    )
    assert shipped.content_digest == PluginContentDigest("b" * 64)


def test_missing_shipped_document_admits_without_creating_shared_entry(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("d" * 64)
    shared = tmp_path / "shipped"
    shared.mkdir()

    def validate(target, *, content_digest):
        del target
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginDeclarationStore(cache, validator=validate, shared_root=shared)
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert result.declarations.content_digest == digest
    assert list(shared.iterdir()) == []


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

    def validate(target, *, content_digest):
        calls.append(target)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    with InstanceCache.open(
        tmp_path / "cache", keep={"plugin-declarations": (declaration_key(digest),)}
    ) as cache:
        store = PluginDeclarationStore(cache, validator=validate)
        for _ in range(2):
            result = store.validate_declarations(
                ValidationTarget(plugin_dir=tmp_path), content_digest=digest
            )
            assert result.declarations.content_digest == digest
    assert len(calls) == 1


def _admitting(calls: list[PluginContentDigest]):
    def validate(target, *, content_digest):
        del target
        calls.append(content_digest)
        return PluginValidationResult(
            declarations=PluginDeclarationDocument(content_digest=content_digest)
        )

    return validate


def _refusing(target, *, content_digest):
    raise AssertionError(f"Admission must not run for {content_digest}")


def test_a_second_fresh_instance_reuses_the_users_admitted_document(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("1" * 64)
    user_cache = tmp_path / "user-cache"
    calls: list[PluginContentDigest] = []
    with InstanceCache.open(tmp_path / "first") as cache:
        first = PluginDeclarationStore(
            cache, validator=_admitting(calls), user_cache_root=user_cache
        )
        admitted = first.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert first.report([digest]).sources[digest] is DeclarationSource.ADMITTED
    assert calls == [digest]
    with InstanceCache.open(tmp_path / "second") as cache:
        second = PluginDeclarationStore(
            cache, validator=_refusing, user_cache_root=user_cache
        )
        reused = second.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
        assert second.report([digest]).sources[digest] is DeclarationSource.SHARED
        assert (second.root / declaration_key(digest) / "declarations.json").is_file()
    assert reused.declarations == admitted.declarations


def test_a_changed_package_or_generator_is_admitted_again(tmp_path: Path) -> None:
    user_cache = tmp_path / "user-cache"
    first, changed = PluginContentDigest("2" * 64), PluginContentDigest("7" * 64)
    calls: list[PluginContentDigest] = []
    for index, digest in enumerate((first, changed)):
        with InstanceCache.open(tmp_path / f"instance-{index}") as cache:
            store = PluginDeclarationStore(
                cache, validator=_admitting(calls), user_cache_root=user_cache
            )
            store.validate_declarations(
                ValidationTarget(plugin_dir=tmp_path), content_digest=digest
            )
            assert store.report([digest]).sources[digest] is DeclarationSource.ADMITTED
    assert calls == [first, changed]
    # The same package under other generator sources is another key, admitted
    # by a process that never saw the first.
    marks = tmp_path / "validations"
    marks.mkdir()
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(1)
    results = context.Queue()
    process = context.Process(
        target=admit_declaration,
        args=(
            str(user_cache),
            str(tmp_path / "instance-generator"),
            str(first),
            str(marks),
            start,
            results,
            "changed-generator-sources",
        ),
    )
    process.start()
    source, _ = results.get(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    process.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert process.exitcode == 0
    assert source == DeclarationSource.ADMITTED.value
    assert len(list(marks.iterdir())) == 1
    for key in (
        declaration_key(first),
        declaration_key(changed),
        declaration_key(first, "changed-generator-sources"),
    ):
        assert (user_cache / key / "declarations.json").is_file()


def test_a_damaged_shared_document_is_not_used_and_is_replaced(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("3" * 64)
    user_cache = tmp_path / "user-cache"
    entry = user_cache / declaration_key(digest)
    entry.mkdir(parents=True)
    (entry / "declarations.json").write_text(
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("4" * 64)
        ).model_dump_json(),
        encoding="utf-8",
    )
    calls: list[PluginContentDigest] = []
    with InstanceCache.open(tmp_path / "instance") as cache:
        store = PluginDeclarationStore(
            cache, validator=_admitting(calls), user_cache_root=user_cache
        )
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
    assert result.declarations.content_digest == digest
    assert calls == [digest]
    repaired = decode_plugin_declaration_document(
        (entry / "declarations.json").read_bytes()
    )
    assert repaired.content_digest == digest


def test_an_unusable_user_cache_never_fails_an_admission(tmp_path: Path) -> None:
    digest = PluginContentDigest("5" * 64)
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the cache directory should be", encoding="utf-8")
    calls: list[PluginContentDigest] = []
    with InstanceCache.open(tmp_path / "instance") as cache:
        store = PluginDeclarationStore(
            cache, validator=_admitting(calls), user_cache_root=blocked / "cache"
        )
        result = store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
    assert result.declarations.content_digest == digest
    assert calls == [digest]


def test_the_user_cache_keeps_a_bounded_number_of_the_newest_keys(
    tmp_path: Path,
) -> None:
    cache = UserDeclarationCache(tmp_path / "user-cache", retained_entries=2)
    digests = [PluginContentDigest(f"{index}" * 64) for index in (6, 7, 8)]
    keys = [declaration_key(digest) for digest in digests]
    for age, (digest, key) in enumerate(zip(digests, keys, strict=True)):
        document = PluginDeclarationDocument(content_digest=digest)
        with cache.admitting(key):
            cache.publish(key, digest, document.model_dump_json().encode("utf-8"))
        os.utime(cache.root / key, (1_000_000 + age, 1_000_000 + age))
    assert [
        cache.read(key, digest) is not None
        for digest, key in zip(digests, keys, strict=True)
    ] == [False, True, True]


def test_concurrent_first_starts_publish_one_valid_document(tmp_path: Path) -> None:
    digest = "9" * 64
    user_cache = tmp_path / "user-cache"
    marks = tmp_path / "validations"
    marks.mkdir()
    context = multiprocessing.get_context("spawn")
    workers = 4
    start = context.Barrier(workers)
    results = context.Queue()
    processes = [
        context.Process(
            target=admit_declaration,
            args=(
                str(user_cache),
                str(tmp_path / f"instance-{index}"),
                digest,
                str(marks),
                start,
                results,
            ),
        )
        for index in range(workers)
    ]
    for process in processes:
        process.start()
    reports = [
        results.get(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS) for _ in processes
    ]
    for process in processes:
        process.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert process.exitcode == 0
    assert len(list(marks.iterdir())) == 1
    assert {document for _, document in reports} == {reports[0][1]}
    assert sorted(source for source, _ in reports).count("admitted") == 1
    entries = [child for child in user_cache.iterdir() if child.is_dir()]
    assert len(entries) == 1
    assert (
        decode_plugin_declaration_document(
            (entries[0] / "declarations.json").read_bytes()
        ).content_digest
        == digest
    )


def test_the_declaration_key_changes_with_the_format_revision() -> None:
    digest = PluginContentDigest("6" * 64)

    assert declaration_key(digest, "sources") != declaration_key(
        digest, "sources", format_revision=2
    )


def test_a_shared_document_of_another_revision_is_not_used_and_is_replaced(
    tmp_path: Path,
) -> None:
    digest = PluginContentDigest("8" * 64)
    user_cache = tmp_path / "user-cache"
    entry = user_cache / declaration_key(digest)
    entry.mkdir(parents=True)
    stale = PluginDeclarationDocument(content_digest=digest).model_dump(mode="json")
    stale["format_revision"] += 1
    (entry / "declarations.json").write_text(json.dumps(stale), encoding="utf-8")
    calls: list[PluginContentDigest] = []
    with InstanceCache.open(tmp_path / "instance") as cache:
        store = PluginDeclarationStore(
            cache, validator=_admitting(calls), user_cache_root=user_cache
        )
        store.validate_declarations(
            ValidationTarget(plugin_dir=tmp_path), content_digest=digest
        )
    assert calls == [digest]
    assert (
        decode_plugin_declaration_document(
            (entry / "declarations.json").read_bytes()
        ).content_digest
        == digest
    )


def _plugin_with_an_optional_package(root: Path) -> Path:
    plugin = root / "plugin"
    (plugin / "dev.perdura").mkdir(parents=True)
    (plugin / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    (plugin / "plugin.json").write_text(
        json.dumps(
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
        ),
        encoding="utf-8",
    )
    return plugin


def _install_the_optional_package(site: Path) -> None:
    metadata = site / "perdura_optional_probe-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: perdura-optional-probe\nVersion: 1.0\n",
        encoding="utf-8",
    )
    (site / "perdura_optional_probe.py").write_text("", encoding="utf-8")


def test_a_document_written_without_a_declared_package_ends_when_it_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = PluginContentDigest("7c" * 32)
    target = ValidationTarget(plugin_dir=_plugin_with_an_optional_package(tmp_path))
    calls: list[PluginContentDigest] = []

    def declarations(instance: str) -> None:
        with InstanceCache.open(tmp_path / instance) as cache:
            store = PluginDeclarationStore(
                cache,
                validator=_admitting(calls),
                user_cache_root=tmp_path / "user-cache",
            )
            assert store.validate_declarations(
                target, content_digest=digest
            ).declarations

    declarations("first")
    declarations("second")
    assert len(calls) == 1
    site = tmp_path / "site"
    _install_the_optional_package(site)
    with monkeypatch.context() as installed:
        installed.syspath_prepend(str(site))
        declarations("third")
        assert len(calls) == 2
    # The complete document also serves where the package is missing.
    declarations("fourth")
    assert len(calls) == 2
