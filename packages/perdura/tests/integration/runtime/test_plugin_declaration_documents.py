"""Host package loading consumes admitted data without executing package code."""

from pathlib import Path

import pytest
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.package_archive import build_canonical_source_package

pytestmark = pytest.mark.contract_family("runtime.plugins")


def test_host_package_metadata_load_does_not_execute_its_module(tmp_path: Path) -> None:
    root = tmp_path / "package"
    (root / "dev.perdura").mkdir(parents=True)
    (root / "dev.perdura" / "plugin.py").write_text(
        "raise RuntimeError('metadata executed plugin code')\n", encoding="utf-8"
    )
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "data-plugin",
            "version": "1.0.0",
            "description": "Admitted data",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                }
            },
        }
    )
    (root / "plugin.json").write_text(
        manifest.model_dump_json(by_alias=True), encoding="utf-8"
    )
    canonical = build_canonical_source_package(root)
    content = canonical.content
    digest = canonical.content_digest
    package = PluginPackage(
        manifest=manifest,
        root=root,
        content=content,
        content_digest=digest,
        declarations=PluginDeclarationDocument(content_digest=digest),
    )
    manager = PluginManager(
        PluginContext(plugin_name="host", registry=PluginRegistry()),
        package_loader=lambda: (package,),
    )
    status = manager.load_package(package)
    assert status.status is PluginLoadStatus.LOADED
