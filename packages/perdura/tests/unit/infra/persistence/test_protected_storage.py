"""The protected instance storage set, read from the instance as it is."""

from __future__ import annotations

from pathlib import Path

from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_namespace_root,
    context_resources_root,
    context_shared_root,
    context_store_path,
)
from perdura.infra.persistence.instance.protected_storage import (
    protected_storage_roots,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_private_root,
)
from perdura.primitive.identities import ContextId

# The Host's own state directly under an instance root, by its on-disk names.
_HOST_STATE_NAMES = (
    "runtime-diagnostics.db",
    "runtime-diagnostics.db-journal",
    "runtime-diagnostics.db-shm",
    "runtime-diagnostics.db-wal",
    "traces.db",
    "traces.db-journal",
    "traces.db-shm",
    "traces.db-wal",
    "config.yml",
    "runtime_status.json",
    "health_report.json",
    "secrets",
    "mcp-oauth",
    "plugins",
)


def test_the_host_state_and_every_context_store_are_protected(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    cache = tmp_path / "cache"
    owners = (ContextId("first"), ContextId("second"))
    for owner in owners:
        context_store_path(instance, owner).parent.mkdir(parents=True)
        context_shared_root(instance, owner).mkdir(parents=True)
    instance_private_root(instance).mkdir(parents=True)
    (instance / "traces.db").write_bytes(b"")
    (instance / "runtime-diagnostics.db").write_bytes(b"")
    for directory in ("secrets", "plugins", "mcp-oauth"):
        (instance / directory).mkdir()
    (instance / "contexts" / "linked-context").symlink_to(
        context_store_path(instance, owners[0]).parent
    )
    root = instance.resolve()

    assert set(protected_storage_roots(instance, cache)) == {
        instance_private_root(root),
        cache.resolve(),
        *(root / name for name in _HOST_STATE_NAMES),
        *(
            path
            for owner in owners
            for path in (
                context_store_path(root, owner),
                *(
                    Path(str(context_store_path(root, owner)) + suffix)
                    for suffix in ("-journal", "-shm", "-wal")
                ),
                context_resources_root(root, owner),
                context_namespace_root(root, owner),
                context_environment_root(root, owner),
                context_media_inputs_root(root, owner),
            )
        ),
    }


def test_host_state_is_protected_before_it_exists(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    instance.mkdir()

    protected = set(protected_storage_roots(instance, tmp_path / "cache"))

    assert {instance.resolve() / name for name in _HOST_STATE_NAMES} <= protected


def test_a_context_created_later_is_protected_the_next_time_it_is_asked(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    instance_private_root(instance).mkdir(parents=True)
    before = protected_storage_roots(instance, tmp_path / "cache")
    owner = ContextId("third")
    context_store_path(instance, owner).parent.mkdir(parents=True)

    after = protected_storage_roots(instance, tmp_path / "cache")

    assert set(after) - set(before) == {
        context_store_path(instance, owner),
        *(
            Path(str(context_store_path(instance, owner)) + suffix)
            for suffix in ("-journal", "-shm", "-wal")
        ),
        context_resources_root(instance, owner),
        context_media_inputs_root(instance, owner),
        context_namespace_root(instance, owner),
        context_environment_root(instance, owner),
    }
