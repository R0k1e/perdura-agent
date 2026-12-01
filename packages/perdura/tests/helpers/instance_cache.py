"""The Instance cache owned by this test process."""

from __future__ import annotations

import atexit
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.instance_cache import InstanceCache

_RESOURCES = ExitStack()
atexit.register(_RESOURCES.close)
# Disposable test I/O: the cache root is removed when this test process exits.
_INSTANCE_CACHE = _RESOURCES.enter_context(
    InstanceCache.open(
        Path(
            _RESOURCES.enter_context(
                TemporaryDirectory(prefix="perdura-test-instance-cache-")
            )
        )
    )
)
_PLUGIN_PACKAGE_ROOTS = PluginPackageRootStore(_INSTANCE_CACHE)


def instance_cache_for_tests() -> InstanceCache:
    """Return the Instance cache this test process holds."""

    return _INSTANCE_CACHE


def plugin_package_root_store_for_tests() -> PluginPackageRootStore:
    """Return the Plugin source store this test process's cache owns."""

    return _PLUGIN_PACKAGE_ROOTS


__all__ = ["instance_cache_for_tests", "plugin_package_root_store_for_tests"]
