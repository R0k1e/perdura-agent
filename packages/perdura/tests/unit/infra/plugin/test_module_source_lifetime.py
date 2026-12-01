"""A cached runtime module retains the source root its factories still use."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

import pytest
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.instance_cache import InstanceCache


@runtime_checkable
class _ReadPayload(Protocol):
    def __call__(self) -> str: ...


def test_a_shared_module_keeps_its_source_when_the_first_instance_closes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "plugin.json").write_text(
        '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        '"name":"source-lifetime","version":"1.0.0","description":"Source lease"}',
        encoding="utf-8",
    )
    (source / "service.py").write_text(
        "from pathlib import Path\n"
        "def read_payload():\n"
        "    return Path(__file__).with_name('payload.txt').read_text()\n",
        encoding="utf-8",
    )
    (source / "payload.txt").write_text("same immutable package", encoding="utf-8")
    package = build_canonical_source_package(source)
    first_cache = tmp_path / "first-cache"
    with InstanceCache.open(first_cache) as cache:
        store = PluginPackageRootStore(cache)
        with store.hold(package) as root:
            first = PLUGIN_MODULE_LOADER.resolve(
                store.module_package(
                    name=package.manifest.name,
                    content_digest=package.content_digest,
                    root=root,
                ),
                "service:read_payload",
            )
    with InstanceCache.open(first_cache):
        pass
    with InstanceCache.open(tmp_path / "second-cache") as cache:
        store = PluginPackageRootStore(cache)
        with store.hold(package) as root:
            second = PLUGIN_MODULE_LOADER.resolve(
                store.module_package(
                    name=package.manifest.name,
                    content_digest=package.content_digest,
                    root=root,
                ),
                "service:read_payload",
            )
            assert first is second
            assert isinstance(second, _ReadPayload)
            assert second() == "same immutable package"


def test_failed_first_use_releases_its_unused_source_lease(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "plugin.json").write_text(
        '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        '"name":"failed-source-lifetime","version":"1.0.0","description":"Failed source lease"}',
        encoding="utf-8",
    )
    (source / "broken.py").write_text(
        "raise RuntimeError('first use failed')\n", encoding="utf-8"
    )
    package = build_canonical_source_package(source)
    cache_path = tmp_path / "cache"
    with InstanceCache.open(cache_path) as cache:
        store = PluginPackageRootStore(cache)
        with store.hold(package) as root:
            identity = store.module_package(
                name=package.manifest.name,
                content_digest=package.content_digest,
                root=root,
            )
            with pytest.raises(RuntimeError, match="first use failed"):
                PLUGIN_MODULE_LOADER.load_module(identity, "broken")
    with InstanceCache.open(cache_path):
        assert not root.exists()
