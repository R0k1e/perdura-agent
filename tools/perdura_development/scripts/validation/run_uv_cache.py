"""The uv cache a test run's shared Task environments are built with.

A production build uses a uv cache the instance owns, which no Task can write
(`SharedTaskEnvironmentCache.uv_cache`). A test run's cache root is new for
every run, so a cache of its own there would download every dependency of the
build on every run. The run links it to the developer's own uv cache instead,
which is what every build used before the build owned its cache. Only the two
places that create a run's cache root call this: the gate's prebuild and the
root conftest.
"""

from __future__ import annotations

from pathlib import Path

from isolated_user_home import developer_uv_cache
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)


def link_developer_uv_cache(cache_root: Path) -> None:
    """Point `cache_root`'s build uv cache at the developer's uv cache, once."""

    link = SharedTaskEnvironmentCache(cache_root).uv_cache
    if link.is_symlink() or link.exists():
        return
    developer_cache = developer_uv_cache()
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(developer_cache, target_is_directory=True)
    except FileExistsError:
        # Another worker of the same run linked it first.
        return


__all__ = ["link_developer_uv_cache"]
