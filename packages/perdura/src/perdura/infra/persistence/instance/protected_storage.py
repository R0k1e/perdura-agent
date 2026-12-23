"""Protect Host state, Context stores, CAS and execution internals inside writable mounts."""

from __future__ import annotations

from pathlib import Path

from perdura.infra.config.paths import (
    instance_backend_log_dir,
    instance_config_path,
    instance_health_report_path,
    instance_mcp_oauth_dir,
    instance_plugins_dir,
    instance_runtime_status_path,
    instance_secrets_dir,
)
from perdura.infra.persistence.context.layout import (
    context_protected_storage_directories,
    context_protected_storage_files,
    context_runtime_cache_entries,
)
from perdura.infra.persistence.instance.store_layout import (
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_private_root,
    instance_resources_root,
    instance_superseded_root,
    store_db_dir,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME,
    LEGACY_TRACE_DATABASE_NAME,
)


def protected_storage_roots(
    instance_root: Path,
    task_environment_cache_root: Path,
) -> tuple[Path, ...]:
    """Read current physical storage; ordinary workspace and shared capabilities stay separate."""
    root = instance_root.resolve()
    return tuple(
        dict.fromkeys(
            (
                *protected_storage_directories(root, task_environment_cache_root),
                *_instance_root_host_files(root),
                *context_protected_storage_files(root),
            )
        )
    )


def _instance_root_host_files(root: Path) -> tuple[Path, ...]:
    """The Host's own state directly under the instance root."""

    # Databases an earlier release left stay Host-private though nothing writes them.
    databases = (
        root / LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME,
        root / LEGACY_TRACE_DATABASE_NAME,
    )
    return (
        *databases,
        *(
            database.with_name(f"{database.name}{suffix}")
            for database in databases
            for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES
        ),
        instance_config_path(root),
        instance_runtime_status_path(root),
        instance_health_report_path(root),
    )


def private_storage_roots(instance_root: Path) -> tuple[Path, ...]:
    """Host-owned bytes no Run capability may expose, including absent files."""
    root = instance_root.resolve()
    return (
        store_db_dir(instance_private_root(root)),
        instance_resources_root(root),
        instance_superseded_root(root),
        instance_secrets_dir(root),
        instance_mcp_oauth_dir(root),
        instance_plugins_dir(root),
        instance_backend_log_dir(root),
        *_instance_root_host_files(root),
        *context_protected_storage_files(root),
    )


def protected_storage_directories(
    instance_root: Path, task_environment_cache_root: Path
) -> tuple[Path, ...]:
    root = instance_root.resolve()
    return tuple(
        dict.fromkeys(
            (
                task_environment_cache_root.resolve(),
                instance_private_root(root),
                instance_secrets_dir(root),
                instance_mcp_oauth_dir(root),
                instance_plugins_dir(root),
                *context_protected_storage_directories(root),
                *context_runtime_cache_entries(root),
            )
        )
    )


__all__ = [
    "private_storage_roots",
    "protected_storage_directories",
    "protected_storage_roots",
]
