"""Builtin declaration documents that miss every cache are admitted together.

Admission runs one isolated child per Plugin; a start that misses all of them
admits them concurrently within a bound and says once when the shipped
documents are stale.
"""

from __future__ import annotations

import json
from pathlib import Path
from threading import Event, Lock

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin.package import CanonicalPluginPackage
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    Remediation,
    RuleId,
    RuleSeverity,
    Violation,
)
from perdura.bootstrap.host_runtime_services import admit_builtin_plugin_declarations
from perdura.infra.plugin.declaration_store import (
    PLUGIN_DECLARATIONS_AREA,
    PluginDeclarationStore,
    declaration_key,
)
from perdura.infra.plugin.package_archive import (
    build_canonical_source_package,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    prepare_builtin_plugin_declarations,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.primitive.identities import PluginContentDigest

_PLUGIN_COUNT = 9


def _packages(root: Path, tag: str) -> tuple[CanonicalPluginPackage, ...]:
    packages = []
    for index in range(_PLUGIN_COUNT):
        source = root / f"{tag}-{index}"
        (source / "dev.perdura").mkdir(parents=True)
        (source / "dev.perdura" / "plugin.py").write_text(
            "def register(ctx):\n    return None\n"
        )
        (source / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                    "name": f"{tag}-{index}",
                    "version": "1.0.0",
                    "description": "A declaration admission fixture",
                    "extensions": {
                        "dev.perdura": {
                            "abi": 1,
                            "entrypoint": "dev.perdura/plugin.py:register",
                        }
                    },
                }
            )
        )
        packages.append(build_canonical_source_package(source))
    return tuple(packages)


def _document(digest: PluginContentDigest) -> PluginValidationResult:
    return PluginValidationResult(
        declarations=PluginDeclarationDocument(content_digest=digest)
    )


def _store(
    cache: InstanceCache,
    validator,
    *,
    shipped: Path | None = None,
) -> PluginPackageRootStore:
    return PluginPackageRootStore(
        cache,
        declarations=PluginDeclarationStore(
            cache,
            validator=validator,
            shipped_root=shipped,
        ),
    )


def test_misses_are_admitted_concurrently_and_never_beyond_the_bound(
    tmp_path: Path,
) -> None:
    packages = _packages(tmp_path, "concurrent")
    bound = 3
    lock = Lock()
    saturated = Event()
    active = peak = 0
    admitted: list[PluginContentDigest] = []

    def validate(
        plugin_dir: Path,
        manifest: PluginManifest,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult:
        nonlocal active, peak
        del plugin_dir, manifest
        with lock:
            active += 1
            peak = max(peak, active)
            if active == bound:
                saturated.set()
        try:
            if not saturated.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("Admissions never overlapped up to the bound")
            return _document(content_digest)
        finally:
            with lock:
                active -= 1
                admitted.append(content_digest)

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = _store(cache, validate)
        prepare_builtin_plugin_declarations(store, packages, workers=bound)
    assert peak == bound
    assert sorted(admitted) == sorted(package.content_digest for package in packages)


def test_one_rejected_plugin_refuses_the_start_and_publishes_nothing_for_it(
    tmp_path: Path,
) -> None:
    packages = _packages(tmp_path, "rejected")
    rejected = packages[4]

    def validate(
        plugin_dir: Path,
        manifest: PluginManifest,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult:
        del plugin_dir, manifest
        if content_digest != rejected.content_digest:
            return _document(content_digest)
        return PluginValidationResult(
            violations=(
                Violation(
                    severity=RuleSeverity.ERROR,
                    rule_id=RuleId.SURFACE_ENTRYPOINT_NOT_CALLABLE,
                    remediation=Remediation(
                        problem="the entrypoint module is missing",
                        fix="restore it",
                        location="plugin.json:entrypoint",
                    ),
                ),
            )
        )

    with InstanceCache.open(tmp_path / "cache") as cache:
        store = _store(cache, validate)
        with pytest.raises(ValueError):
            prepare_builtin_plugin_declarations(store, packages, workers=3)
        published = store.declarations.root / declaration_key(rejected.content_digest)
        assert not (published / "declarations.json").exists()


def _start_log_levels(
    packages: tuple[CanonicalPluginPackage, ...], store: PluginPackageRootStore
) -> list[str]:
    """Admit as a Host start does and return the levels it logged at."""

    levels: list[str] = []
    handler = logger.add(
        lambda message: levels.append(message.record["level"].name), level="INFO"
    )
    try:
        admit_builtin_plugin_declarations(store, packages)
    finally:
        logger.remove(handler)
    return levels


def _ship(root: Path, packages: tuple[CanonicalPluginPackage, ...]) -> None:
    for package in packages:
        entry = root / declaration_key(package.content_digest)
        entry.mkdir(parents=True)
        (entry / "declarations.json").write_text(
            PluginDeclarationDocument(
                content_digest=package.content_digest
            ).model_dump_json(),
            encoding="utf-8",
        )


def test_a_stale_shipped_set_is_named_once_by_what_it_cost(tmp_path: Path) -> None:
    packages = _packages(tmp_path, "stale")
    shipped = tmp_path / "shipped"
    (shipped / ("0" * 64)).mkdir(parents=True)
    (shipped / ("0" * 64) / "declarations.json").write_text(
        PluginDeclarationDocument(
            content_digest=PluginContentDigest("0" * 64)
        ).model_dump_json(),
        encoding="utf-8",
    )
    outcomes = []
    for _ in range(2):
        keys = tuple(declaration_key(package.content_digest) for package in packages)
        with InstanceCache.open(
            tmp_path / "cache", keep={PLUGIN_DECLARATIONS_AREA: keys}
        ) as cache:
            store = _store(
                cache,
                lambda plugin_dir, manifest, *, content_digest: _document(
                    content_digest
                ),
                shipped=shipped,
            )
            outcomes.append(_start_log_levels(packages, store))
    # The first start admitted every package; the restart reads what it kept.
    assert outcomes == [["WARNING"], []]


def test_a_matching_or_absent_shipped_set_logs_nothing(tmp_path: Path) -> None:
    packages = _packages(tmp_path, "matching")
    shipped = tmp_path / "shipped"
    _ship(shipped, packages)
    absent = tmp_path / "absent"
    absent.mkdir()
    outcomes = []
    for name, root in (("matching", shipped), ("absent", absent)):
        with InstanceCache.open(tmp_path / f"cache-{name}") as cache:
            store = _store(
                cache,
                lambda plugin_dir, manifest, *, content_digest: _document(
                    content_digest
                ),
                shipped=root,
            )
            outcomes.append(_start_log_levels(packages, store))
    assert outcomes == [[], []]


def test_a_core_plugin_takes_only_its_shipped_document_and_is_never_admitted(
    tmp_path: Path,
) -> None:
    source = tmp_path / "primitives"
    (source / "dev.perdura").mkdir(parents=True)
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n"
    )
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "primitives",
                "version": "1.0.0",
                "description": "A core declaration fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )
    packages = (build_canonical_source_package(source),)
    admitted: list[PluginContentDigest] = []

    def validate(
        plugin_dir: Path,
        manifest: PluginManifest,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult:
        del plugin_dir, manifest
        admitted.append(content_digest)
        return _document(content_digest)

    shipped = tmp_path / "shipped"
    shipped.mkdir()
    with InstanceCache.open(tmp_path / "cache") as cache:
        store = _store(cache, validate, shipped=shipped)
        with pytest.raises(ValueError, match="shipped declaration document"):
            prepare_builtin_plugin_declarations(store, packages)
        _ship(shipped, packages)
        prepare_builtin_plugin_declarations(store, packages)
    assert admitted == []
