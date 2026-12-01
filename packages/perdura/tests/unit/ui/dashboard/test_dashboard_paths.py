import json
from pathlib import Path

from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.resource.dashboard_assets import DASHBOARD_ASSETS_DIR
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.instance_cache import InstanceCache


def test_plugin_ui_assets_resolve_from_manifests(tmp_path: Path) -> None:
    assert DASHBOARD_ASSETS_DIR.parts[-2:] == ("assets", "dashboard")
    source = tmp_path / "packages" / "review-panel"
    extension = source / "dev.perdura"
    extension.mkdir(parents=True)
    (extension / "plugin.py").write_text("def register(ctx):\n    return None\n")
    (source / "dashboard").mkdir()
    (source / "dashboard" / "index.html").write_text(
        "<!doctype html><title>Review panel</title>"
    )
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "review-panel",
                "version": "1.0.0",
                "description": "UI asset fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                        "ui": {
                            "icon": "gauge",
                            "path": "dashboard/index.html",
                        },
                    }
                },
            }
        )
    )
    with (
        InstanceCache.open(tmp_path / "cache") as cache,
        open_builtin_plugin_package_snapshot(
            PluginPackageRootStore(cache),
            packages=canonical_builtin_plugin_packages(source.parent),
        ) as discovered,
    ):
        (package,) = discovered
        view = package.manifest.ui
        assert view is not None
        assert (
            package.root / view.path
        ).read_text() == "<!doctype html><title>Review panel</title>"
