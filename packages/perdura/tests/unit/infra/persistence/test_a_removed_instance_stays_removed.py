"""A removed Instance root stays removed whatever store writes next.

Only Instance creation and Host start create the Instance root and its fixed
directories. While a Host holds the root, a store write that comes after the
root was removed -- even one the root lease has not yet observed -- fails
instead of bringing the root back.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.config.paths import (
    instance_mcp_oauth_state_path,
    instance_secrets_dir,
)
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.persistence.instance.store_layout import (
    create_instance_layout,
    instance_cache_root,
    instance_message_log_path,
    instance_resources_root,
    instance_shared_blob_owners_root,
    instance_task_environments_root,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.execution.task_environment import (
    TaskEnvironmentSeedIdentity,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.sandbox.blob_store import create_shared_blob_journal
from perdura.infra.runtime.shutdown_debt import (
    ShutdownDebtPublication,
    ShutdownDebtRecord,
    reclaim_shutdown_debt,
)
from perdura.infra.telemetry.otel import LocalTraceCapture, build_tracer_provider
from perdura.infra.telemetry.span_file import resolve_span_file_path
from perdura.kernel.execution.profile_config import OTelConfig, OTelExporterType
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.primitive.identities import ContextId

type Write = Callable[[], Awaitable[object]]


def _instance_message_log(root: Path) -> Write:
    async def write() -> object:
        definitions, _ = compose_effective_message_definition_registry(
            build_instance_message_definitions()
        )
        log = await SQLiteMessageLog.create_exclusive(
            instance_message_log_path(root),
            definitions=definitions,
            scope=MessageScope.INSTANCE,
            owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
        )
        await log.close()
        return log

    return write


def _api_token(root: Path) -> Write:
    token = InstanceApiToken(root)

    async def write() -> object:
        return token.rotate()

    return write


def _mcp_oauth_state(root: Path) -> Write:
    store = JsonFileMcpOAuthStateStore(
        instance_mcp_oauth_state_path(root), clock=lambda: 0.0
    )

    async def write() -> object:
        return store.begin_attempt(
            connect_id="connect",
            resource="https://mcp.invalid/resource",
            issuer="https://mcp.invalid",
            client_id="client",
            scopes=(),
            code_verifier="verifier",
        )

    return write


def _secrets(root: Path) -> Write:
    backend = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")

    async def write() -> object:
        backend.set("name", "value")
        return backend

    return write


def _shutdown_evidence(root: Path) -> Write:
    publication = ShutdownDebtPublication(root)
    # The identity of a process that has already ended.
    record = ShutdownDebtRecord(
        processes=(ProcessIdentity(pid=os.getpid(), create_time=1.0),)
    )

    async def write() -> object:
        # A statement that could not be written is reported to the next start.
        published = publication.publish(record)
        await reclaim_shutdown_debt(root)
        return published

    return write


def _instance_cache(root: Path) -> Write:
    async def write() -> object:
        with InstanceCache.open(instance_cache_root(root)) as cache:
            return cache

    return write


def _task_environment_cache(root: Path) -> Write:
    cache = SharedTaskEnvironmentCache(instance_task_environments_root(root))
    identity = TaskEnvironmentSeedIdentity(perdura="a" * 64, perdura_abi="b" * 64)

    async def write() -> object:
        stream = cache.acquire_reader(identity)
        cache.release_reader(stream)
        return stream

    return write


def _instance_resources(root: Path) -> Write:
    store = ContentAddressedResourceStore(instance_resources_root(root))

    async def write() -> object:
        return store.put(b"resource")

    return write


def _context_resources(root: Path) -> Write:
    store = ContentAddressedResourceStore(
        context_resources_root(root, ContextId("context"))
    )

    async def write() -> object:
        return store.put(b"resource")

    return write


def _shared_blob_owners(root: Path) -> Write:
    async def write() -> object:
        return create_shared_blob_journal(instance_shared_blob_owners_root(root))

    return write


@pytest.mark.parametrize(
    ("open_store", "failure"),
    (
        (_instance_message_log, OSError),
        (_api_token, OSError),
        (_mcp_oauth_state, OSError),
        (_secrets, OSError),
        (_shutdown_evidence, OSError),
        (_instance_cache, OSError),
        (_task_environment_cache, OSError),
        (_instance_resources, OSError),
        (_context_resources, OSError),
        (_shared_blob_owners, OSError),
    ),
)
async def test_a_store_write_after_the_root_is_removed_fails_and_keeps_it_removed(
    tmp_path: Path,
    open_store: Callable[[Path], Write],
    failure: type[Exception],
) -> None:
    root = tmp_path / "instance"
    create_instance_layout(root)
    with InstanceRootLease(root):
        write = open_store(root)
        shutil.rmtree(root)

        with pytest.raises(failure):
            await write()

    assert not root.exists(), tuple(tmp_path.rglob("*"))


async def test_a_span_export_after_the_root_is_removed_fails_and_keeps_it_removed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    create_instance_layout(root)
    with InstanceRootLease(root):
        provider = build_tracer_provider(
            OTelConfig(exporter_type=OTelExporterType.NONE),
            LocalTraceCapture(span_path=resolve_span_file_path(root)),
        )
        assert provider is not None
        shutil.rmtree(root)

        with provider.get_tracer("removed-instance").start_as_current_span("step"):
            pass
        provider.shutdown()

    assert not root.exists(), tuple(tmp_path.rglob("*"))
