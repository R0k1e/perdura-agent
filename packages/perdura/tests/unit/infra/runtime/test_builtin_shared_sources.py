"""Builtin package bytes own their transitive shared Plugin implementation sources."""

from __future__ import annotations

import json
from pathlib import Path

from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime import builtin_plugin_packages
from perdura.infra.runtime.instance_cache import InstanceCache
from pytest import MonkeyPatch


def test_shared_source_edits_create_independent_executable_builtin_snapshots(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    plugins = tmp_path / "src" / "perdura" / "plugins"
    builtin = plugins / "builtin"
    package_root = builtin / "fixture"
    (package_root / "dev.perdura").mkdir(parents=True)
    (package_root / "dev.perdura" / "plugin.py").write_text(
        "from perdura.plugins.tool.shared import VALUE\n"
        "def register(ctx):\n    return None\n"
    )
    (package_root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "fixture",
                "version": "1.0.0",
                "description": "Shared source fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )
    shared = plugins / "tool" / "shared.py"
    shared.parent.mkdir()
    shared.write_text("from perdura.plugins.gateway.common.value import VALUE\n")
    dependency = plugins / "gateway" / "common" / "value.py"
    dependency.parent.mkdir(parents=True)
    dependency.write_text("VALUE = 1\n")
    monkeypatch.setattr(
        builtin_plugin_packages, "builtin_plugins_root", lambda: builtin
    )

    (before,) = builtin_plugin_packages.canonical_builtin_plugin_packages()
    dependency.write_text("VALUE = 2\n")
    (after,) = builtin_plugin_packages.canonical_builtin_plugin_packages()

    assert before.content_digest != after.content_digest
    before_members = read_plugin_package_contents(
        before.content, expected_digest=before.content_digest
    ).members
    assert before_members["perdura/plugins/tool/shared.py"] == shared.read_bytes()
    assert before_members["perdura/plugins/gateway/common/value.py"] == b"VALUE = 1\n"
    with InstanceCache.open(tmp_path / "cache") as cache:
        store = PluginPackageRootStore(cache)
        with store.hold(before) as before_root, store.hold(after) as after_root:
            loaded = tuple(
                PLUGIN_MODULE_LOADER.load_module(
                    PluginModulePackage(
                        name=package.manifest.name,
                        content_digest=package.content_digest,
                        root=root,
                    ),
                    "dev.perdura/plugin.py",
                ).VALUE
                for package, root in ((before, before_root), (after, after_root))
            )
    assert loaded == (1, 2)
