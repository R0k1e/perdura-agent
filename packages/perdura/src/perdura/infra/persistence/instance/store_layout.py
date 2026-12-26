"""Single authority for the durable instance and Job on-disk store layout.

Every durable store path resolves through this module so no call site can misspell
the layout and write a store to the wrong place. Helpers append segments to the
given root verbatim and never resolve it: the caller owns path resolution.

`create_instance_layout` is the one creator of the Instance root and its fixed
directories. While a Host holds them, `perdura.primitive.durable_io` refuses
to recreate any of them, so a removed root stays removed and the write fails.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.workdir import MEMORY_ROOT_RELATIVE, SHARED_ROOT_RELATIVE
from perdura.primitive.durable_io import ensure_directory

_INSTANCE_DIR = "_instance"
_CONTEXTS = "contexts"
_DB_SUBDIR = "db"
_RESOURCES = "resources"
_SUPERSEDED = "superseded"
_UPGRADE_SNAPSHOT = "upgrade-snapshot"
_UPGRADE_BACKUP = "upgrade-backup"
_UPGRADE_SNAPSHOT_STAGING_SUFFIX = ".partial"
_RETIRED_SUFFIX = ".retired"
UPGRADE_SNAPSHOT_STORES = "stores"
_TASK_ENVIRONMENTS = "task-environments"
_CACHE = "cache"
_MEMORY = "memory"
_HOME = "home"
_PLUGIN_PYTHON = "plugin-python"

DOMAIN_DB_NAME = "domain.db"
DOMAIN_DB_PROVISIONING_NAME = "domain.db.provisioning"
DOMAIN_DATABASE_NAMES = frozenset({DOMAIN_DB_NAME, DOMAIN_DB_PROVISIONING_NAME})

# The sole authority for the SQLite-owned sidecar suffixes a journal-mode
# database may carry beside itself: a transient rollback `-journal` file
# mid-transaction, or the persistent `-shm`/`-wal` pair a database opened
# with `PRAGMA journal_mode=WAL` keeps for as long as it is open. Every store
# validator that recognises one SQLite database's sidecars (the instance
# generation gate, the Job log provisioner) reads this same tuple rather than
# restating the suffix set.
SQLITE_JOURNAL_SIDECAR_SUFFIXES: tuple[str, ...] = ("-journal", "-shm", "-wal")

# The same directory as ``shared_memory_dir``, spelled in the vocabulary the
# Files surface serves Job paths in, so a reader outside this process resolves
# Memory links against a path Files actually accepts.
JOB_MEMORY_FILES_PATH = f"{SHARED_ROOT_RELATIVE}/{MEMORY_ROOT_RELATIVE}"


def store_db_dir(root: Path) -> Path:
    """Return the ``db`` directory of one Job root."""

    return root / _DB_SUBDIR


def store_message_log_path(root: Path) -> Path:
    """Return the canonical ``db/domain.db`` MessageLog path under ``root``."""

    return root / _DB_SUBDIR / DOMAIN_DB_NAME


def store_provisioning_path(root: Path) -> Path:
    """Return the ``db/domain.db.provisioning`` staging path under ``root``."""

    return root / _DB_SUBDIR / DOMAIN_DB_PROVISIONING_NAME


def store_resources_root(root: Path) -> Path:
    """Return the content-addressed ``resources`` directory under ``root``."""

    return root / _RESOURCES


def instance_private_root(instance_root: Path) -> Path:
    """Return the ``_instance`` private subtree of one instance root."""

    return instance_root / _INSTANCE_DIR


def instance_contexts_root(instance_root: Path) -> Path:
    """Return the directory holding every Context store root."""

    return instance_root / _CONTEXTS


def instance_fixed_directories(instance_root: Path) -> tuple[Path, ...]:
    """Return the directories every Instance has, outermost first."""

    private_root = instance_private_root(instance_root)
    return (
        private_root,
        store_db_dir(private_root),
        instance_contexts_root(instance_root),
    )


def create_instance_root(instance_root: Path) -> None:
    """Create only the Instance root.

    Host start validation holds the root before the generation gate decides
    whether the stored Instance may run, so a rejected Instance keeps its
    entries exactly as they were.
    """

    instance_root.mkdir(parents=True, exist_ok=True)


def create_instance_layout(instance_root: Path) -> None:
    """Create the Instance root and its fixed directories.

    Instance creation and Host start validation call this; no other writer
    creates the root or a fixed directory.
    """

    create_instance_root(instance_root)
    for directory in instance_fixed_directories(instance_root):
        ensure_directory(directory)


def instance_api_token_path(instance_root: Path) -> Path:
    """Return the Instance operator credential file."""

    return instance_private_root(instance_root) / "api-token"


def instance_api_token_lock_path(instance_root: Path) -> Path:
    """Return the stable lock inode serializing credential publication."""

    return instance_private_root(instance_root) / "api-token.lock"


def instance_dashboard_devices_path(instance_root: Path) -> Path:
    """Return the Funnel-admitted Dashboard device registry file."""

    return instance_private_root(instance_root) / "dashboard-devices.json"


def instance_remote_access_path(instance_root: Path) -> Path:
    """Return what a Host leaves to the next of its remote access."""

    return instance_private_root(instance_root) / "remote-access.json"


def instance_process_mark_path(instance_root: Path) -> Path:
    """Return the empty file that every process of this Instance holds open."""

    return instance_private_root(instance_root) / "process-mark"


def instance_message_log_path(instance_root: Path) -> Path:
    """Return the sole canonical instance-scope MessageLog path."""

    return instance_root / _INSTANCE_DIR / _DB_SUBDIR / DOMAIN_DB_NAME


def instance_resources_root(instance_root: Path) -> Path:
    """Return the instance-scope content-addressed ``resources`` directory."""

    return instance_root / _INSTANCE_DIR / _RESOURCES


def instance_task_environments_root(instance_root: Path) -> Path:
    """Return the shared, identity-keyed Task-environment cache root.

    Deliberately derived from the same instance root that yields every Task
    runtime root (`<instance_root>/<job_id>/tasks/<task_id>`), so a published
    entry and the Task generations cloned from it are on one filesystem by
    construction. That is the property a clone needs -- a copy-on-write clone
    cannot cross a device boundary, and the cross-device fallback is a full
    physical copy of an entire Python environment.
    """

    return instance_private_root(instance_root) / _TASK_ENVIRONMENTS


def instance_cache_root(instance_root: Path) -> Path:
    """Return the Instance cache root.

    Everything under it is re-derivable from canonical state plus an
    immutable identity, so removing it while no Host runs loses nothing.
    """

    return instance_private_root(instance_root) / _CACHE


def instance_plugin_python_root(instance_root: Path) -> Path:
    """Return where on-demand Plugin Python dependencies are installed.

    A Plugin whose dependency is not shipped with Perdura installs it here
    with `perdura plugin-deps install`; the Host appends this directory to its
    import path. It is Instance-owned because the shipped runtime may be
    sealed, and outside the Instance cache because the cache is pruned to the
    areas a Host keeps.
    """

    return instance_private_root(instance_root) / _PLUGIN_PYTHON


def instance_replaced_plugin_python_root(instance_root: Path) -> Path:
    """Return where an installation keeps the packages it is replacing.

    It exists only between the two renames that publish a new copy, so when
    it is there without the packages' own directory, it holds them.
    """

    return instance_private_root(instance_root) / f"{_PLUGIN_PYTHON}-replaced"


def instance_shared_blob_owners_root(instance_root: Path) -> Path:
    """Return allocation ownership retained until POSIX segments are released."""
    return instance_private_root(instance_root) / "shared-blob-owners"


def instance_home_dir(instance_root: Path) -> Path:
    """Return this instance's disk across Jobs, bound as `me.homedir`.

    On disk it is `<instance>/_instance/home`. It is the one `_instance`
    subtree a Task may write.
    """

    return instance_private_root(instance_root) / _HOME


def instance_memory_dir(instance_root: Path) -> Path:
    """Return the instance memory store every Job's Agent reads and writes.

    The one store the instance owns beside each Job's own. It is
    `instance_home_dir / "memory"` and is never operator-declared or
    redirectable.
    """

    return instance_home_dir(instance_root) / _MEMORY


def instance_superseded_root(instance_root: Path) -> Path:
    """Return the subtree reserved for retained pre-upgrade store bytes."""

    return instance_private_root(instance_root) / _SUPERSEDED


def instance_upgrade_snapshot_root(instance_root: Path) -> Path:
    """Return the copy of the stores a version switch restores on failure."""

    return instance_superseded_root(instance_root) / _UPGRADE_SNAPSHOT


def instance_upgrade_snapshot_staging_root(instance_root: Path) -> Path:
    """Return the unpublished staging directory of an in-progress snapshot."""

    snapshot_root = instance_upgrade_snapshot_root(instance_root)
    return snapshot_root.with_name(
        snapshot_root.name + _UPGRADE_SNAPSHOT_STAGING_SUFFIX
    )


def instance_upgrade_backup_root(instance_root: Path) -> Path:
    """Return the Instance as it was before its stores were last converted."""

    return instance_superseded_root(instance_root) / _UPGRADE_BACKUP


def instance_upgrade_backup_staging_root(instance_root: Path) -> Path:
    """Return the unpublished staging directory of an in-progress backup."""

    backup_root = instance_upgrade_backup_root(instance_root)
    return backup_root.with_name(backup_root.name + _UPGRADE_SNAPSHOT_STAGING_SUFFIX)


def instance_upgrade_backup_retired_root(instance_root: Path) -> Path:
    """Return where a backup nobody needs any more waits for its removal."""

    backup_root = instance_upgrade_backup_root(instance_root)
    return backup_root.with_name(backup_root.name + _RETIRED_SUFFIX)


def upgrade_snapshot_store(instance_root: Path, store: Path) -> Path:
    """Where the snapshot keeps its copy of one Instance-relative store."""

    return (
        instance_upgrade_snapshot_root(instance_root) / UPGRADE_SNAPSHOT_STORES / store
    )


__all__ = [
    "DOMAIN_DATABASE_NAMES",
    "DOMAIN_DB_NAME",
    "DOMAIN_DB_PROVISIONING_NAME",
    "JOB_MEMORY_FILES_PATH",
    "SQLITE_JOURNAL_SIDECAR_SUFFIXES",
    "UPGRADE_SNAPSHOT_STORES",
    "create_instance_layout",
    "create_instance_root",
    "instance_api_token_lock_path",
    "instance_api_token_path",
    "instance_cache_root",
    "instance_contexts_root",
    "instance_dashboard_devices_path",
    "instance_fixed_directories",
    "instance_home_dir",
    "instance_memory_dir",
    "instance_message_log_path",
    "instance_plugin_python_root",
    "instance_private_root",
    "instance_process_mark_path",
    "instance_remote_access_path",
    "instance_replaced_plugin_python_root",
    "instance_resources_root",
    "instance_shared_blob_owners_root",
    "instance_superseded_root",
    "instance_task_environments_root",
    "instance_upgrade_backup_retired_root",
    "instance_upgrade_backup_root",
    "instance_upgrade_backup_staging_root",
    "instance_upgrade_snapshot_root",
    "instance_upgrade_snapshot_staging_root",
    "store_db_dir",
    "store_message_log_path",
    "store_provisioning_path",
    "store_resources_root",
    "upgrade_snapshot_store",
]
