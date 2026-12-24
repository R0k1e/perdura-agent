from __future__ import annotations

from pathlib import Path

from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    builtin_plugin_package_identities,
    builtin_plugins_root,
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.instance_cache import InstanceCache

# A Message whose producer was deleted keeps its definition and its reducer so
# that a retained log still decodes, and loses its presentation because no Agent
# is ever shown one again. Naming the
# exception here is the point: every other declared definition is projected, and
# a second unprojected name would have to be decided the same way.


def test_in_memory_builtin_identities_match_the_admitted_snapshot(
    tmp_path: Path,
) -> None:
    """Canonical bytes retain identity independently of executable roots."""

    store_root = tmp_path / "package-roots"
    with (
        InstanceCache.open(store_root) as cache,
        open_builtin_plugin_package_snapshot(
            PluginPackageRootStore(cache), canonical_builtin_plugin_packages()
        ) as held,
    ):
        held_identities = builtin_plugin_package_identities(held)

    in_memory = canonical_builtin_plugin_packages()

    assert builtin_plugin_package_identities(in_memory) == held_identities


def test_a_builtin_snapshot_is_rooted_in_held_store_entries(tmp_path: Path) -> None:
    source_root = builtin_plugins_root().resolve()
    store_root = tmp_path / "package-roots"

    with (
        InstanceCache.open(store_root) as cache,
        open_builtin_plugin_package_snapshot(
            package_roots := PluginPackageRootStore(cache),
            canonical_builtin_plugin_packages(),
        ) as packages,
    ):
        assert packages
        for package in packages:
            assert not package.root.is_relative_to(source_root)
            assert package.root == package_roots.root / str(package.content_digest)
