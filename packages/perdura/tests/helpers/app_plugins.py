"""A Plugin with a UI, shipped beside the built-in packages, for app tests."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)

APP_PLUGIN = "habit-tracker"
APP_VERSION = "1.0.0"


def ship_app_plugin(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write the app's source under `root` and add it to the Host's packages."""

    source = root / APP_PLUGIN
    (source / "dev.perdura").mkdir(parents=True)
    (source / "dashboard").mkdir()
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": APP_PLUGIN,
                "version": APP_VERSION,
                "description": "An app a workspace keeps for its person.",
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
        ),
        encoding="utf-8",
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    (source / "dashboard" / "index.html").write_text(
        "<!doctype html><title>Habit tracker</title>", encoding="utf-8"
    )

    @contextmanager
    def snapshot_with_app(
        package_roots: PluginPackageRootStore,
        packages: tuple[CanonicalPluginPackage, ...],
    ) -> Iterator[tuple[object, ...]]:
        with open_builtin_plugin_package_snapshot(package_roots, packages) as current:
            with open_builtin_plugin_package_snapshot(
                package_roots, packages=canonical_builtin_plugin_packages(root)
            ) as extra:
                yield (*current, *extra)

    monkeypatch.setattr(
        application_host, "open_builtin_plugin_package_snapshot", snapshot_with_app
    )
