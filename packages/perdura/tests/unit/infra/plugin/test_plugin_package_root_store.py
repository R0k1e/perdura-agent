"""The Instance-owned Plugin package root store keeps its entries honest.

A source edit never reaches an entry another holder uses, and loading Plugin
code from an entry leaves nothing a later verification would refuse.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_source_package,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import (
    PLUGIN_PACKAGES_AREA,
    PluginPackageRootStore,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugins_root,
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress

_EDITED_PLUGIN = "email"


def _files(entry: Path) -> dict[str, bytes]:
    return {
        path.relative_to(entry).as_posix(): path.read_bytes()
        for path in entry.rglob("*")
        if path.is_file()
    }


def _canonical_files(
    package: CanonicalPluginPackage | PluginPackage,
) -> dict[str, bytes]:
    assert package.content is not None
    assert package.content_digest is not None
    return dict(
        read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        ).entries
    )


def _write_fixture_package(root: Path) -> None:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "dev.perdura" / "plugin.py").write_text(
        "LOADED = True\n\ndef register(ctx):\n    return None\n"
    )
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "bytecode-fixture",
                "version": "1.0.0",
                "description": "Loads one entrypoint from a store entry",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )


def test_a_source_edit_never_reaches_an_entry_a_holder_uses(tmp_path: Path) -> None:
    source = tmp_path / "builtin-source"
    shutil.copytree(builtin_plugins_root(), source)
    store_root = tmp_path / "package-roots"

    with (
        InstanceCache.open(store_root) as first_cache,
        open_builtin_plugin_package_snapshot(
            PluginPackageRootStore(first_cache),
            canonical_builtin_plugin_packages(source),
            names=frozenset({_EDITED_PLUGIN}),
        ) as (before,),
    ):
        entrypoint = source / _EDITED_PLUGIN / "dev.perdura" / "plugin.py"
        entrypoint.write_bytes(entrypoint.read_bytes() + b"\n# edited\n")
        with (
            InstanceCache.open(store_root) as second_cache,
            open_builtin_plugin_package_snapshot(
                PluginPackageRootStore(second_cache),
                canonical_builtin_plugin_packages(source),
                names=frozenset({_EDITED_PLUGIN}),
            ) as (after,),
        ):
            assert after.content_digest != before.content_digest
            assert after.root != before.root
            assert _files(after.root) == _canonical_files(after)
            assert _files(before.root) == _canonical_files(before)


def test_loading_from_an_entry_leaves_it_verifiable(tmp_path: Path) -> None:
    source = tmp_path / "fixture"
    _write_fixture_package(source)
    canonical = build_canonical_source_package(source)
    store_root = tmp_path / "package-roots"
    registry = PluginRegistry()
    context = PluginContext(
        plugin_name="store-fixture",
        registry=registry,
        egress=host_configured_egress,
    )

    with InstanceCache.open(store_root) as cache:
        store = PluginPackageRootStore(cache)
        with store.hold(canonical) as root:
            document, module_package = store.declaration_document(canonical)
            package = PluginPackage(
                manifest=canonical.manifest,
                root=root,
                content=canonical.content,
                content_digest=canonical.content_digest,
                declarations=document,
                lease_lock=module_package.lease_lock,
            )
            status = PluginManager(
                context, package_loader=lambda: (package,)
            ).load_package(package)
            assert (
                PLUGIN_MODULE_LOADER.resolve(
                    module_package, "dev.perdura/plugin.py:LOADED"
                )
                is True
            )
            published = root.stat().st_ino

    assert status.status is PluginLoadStatus.LOADED
    assert _files(root) == _canonical_files(canonical)
    with InstanceCache.open(
        store_root, keep={PLUGIN_PACKAGES_AREA: (str(canonical.content_digest),)}
    ) as cache:
        with PluginPackageRootStore(cache).hold(canonical) as reopened:
            assert reopened == root
            assert reopened.stat().st_ino == published


def test_a_snapshot_holds_its_captured_bytes_after_the_source_changes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "fixture"
    _write_fixture_package(source)
    captured = build_canonical_source_package(source)
    entrypoint = source / "dev.perdura" / "plugin.py"
    entrypoint.write_bytes(entrypoint.read_bytes() + b"\n# changed after capture\n")
    changed = build_canonical_source_package(source)
    assert captured.content_digest != changed.content_digest
    with (
        InstanceCache.open(tmp_path / "cache") as cache,
        open_builtin_plugin_package_snapshot(
            PluginPackageRootStore(cache), (captured,)
        ) as (held,),
    ):
        assert held.content_digest == captured.content_digest
        assert _files(held.root) == _canonical_files(captured)
