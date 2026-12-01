"""Public Plugin loading behavior for the canonical package entrypoint."""

from __future__ import annotations

import sys
from pathlib import Path

from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import PluginManager
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.instance_cache import InstanceCache


def test_plugin_manager_loads_the_canonical_package_entrypoint(tmp_path: Path) -> None:
    root = tmp_path / "canonical-plugin"
    (root / "dev.perdura").mkdir(parents=True)
    (root / "plugin.json").write_text(
        """
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "canonical-plugin",
  "version": "1.0.0",
  "description": "Canonical entrypoint fixture",
  "extensions": {
    "dev.perdura": {
      "abi": 1,
      "entrypoint": "dev.perdura/plugin.py:register"
    }
  }
}
""".strip(),
        encoding="utf-8",
    )
    (root / "dev.perdura/plugin.py").write_text(
        "def register(ctx):\n    del ctx\n",
        encoding="utf-8",
    )
    package = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(root)
    registry = PluginRegistry()
    with (
        InstanceCache.open(tmp_path / "cache") as cache,
        open_builtin_plugin_package_snapshot(
            PluginPackageRootStore(cache), (package,)
        ) as admitted,
    ):
        manager = PluginManager(
            PluginContext(
                plugin_name="host",
                registry=registry,
                allowed_surfaces=frozenset(
                    {
                        PluginSurface.TOOL,
                        PluginSurface.IM,
                        PluginSurface.DATA_PLANE,
                    }
                ),
            ),
            package_loader=lambda: admitted,
        )
        statuses = manager.load_plugins()

    assert statuses[0].status is PluginLoadStatus.LOADED


def test_a_package_module_loads_under_the_package_namespace(tmp_path: Path) -> None:
    root = tmp_path / "relative-plugin"
    (root / "dev.perdura").mkdir(parents=True)
    (root / "plugin.json").write_text(
        """
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "relative-plugin",
  "version": "1.0.0",
  "description": "Entrypoint importing its own package module",
  "extensions": {
    "dev.perdura": {
      "abi": 1,
      "entrypoint": "dev.perdura/plugin.py:register"
    }
  }
}
""".strip(),
        encoding="utf-8",
    )
    (root / "dev.perdura/plugin.py").write_text(
        "from .helpers import register\n",
        encoding="utf-8",
    )
    helpers = root / "helpers.py"
    helpers.write_text("def register(ctx):\n    del ctx\n", encoding="utf-8")
    package = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(root)
    module_package = PluginModulePackage(
        name=package.manifest.name,
        content_digest=package.content_digest,
        root=root,
    )
    entrypoint = PLUGIN_MODULE_LOADER.load_module(
        module_package, "dev.perdura/plugin.py"
    )
    helper_module = PLUGIN_MODULE_LOADER.load_module(module_package, "helpers")
    assert entrypoint.register is helper_module.register
    assert sys.modules[helper_module.__name__] is helper_module
    assert helper_module.__name__.startswith("_perdura_plugin_")
    assert helper_module.__name__.endswith(".helpers")
