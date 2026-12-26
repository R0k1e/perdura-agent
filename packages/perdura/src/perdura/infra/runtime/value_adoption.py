"""Adopt a Context's retired value directories into its content-addressed store.

Runs once when a Context's owner first opens after its store was upgraded:
each complete value of `python-values/` is put in the store, one adoption fact
indexes the values the index lacks, and the directory is removed. It stays while
one value in it does not read: that one's reader is told so. Each step is
safe to repeat, so an owner stopped part way adopts the same values on its
next open. While a version switch may still return to the version before, the
directory stays for it; once the directory is gone, an open does nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from anyio import to_thread
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.python_value_repository import (
    LegacyValue,
    legacy_values,
    legacy_values_root,
    remove_legacy_values,
)
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import VALUE
from perdura.kernel.context.value_commands import ADOPT_VALUES, AdoptValues
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OccurredAt, RuntimeComponentId


async def adopt_legacy_values(
    actor: ContextActor,
    log: SQLiteMessageLog,
    context_id: ContextId,
    context_root: Path,
    *,
    clock: Callable[[], OccurredAt],
    command_timeout_seconds: float,
    keep_directory: bool,
) -> None:
    if not legacy_values_root(context_root).exists():
        return
    read = await to_thread.run_sync(legacy_values, context_root)
    found = tuple(value for value in read if isinstance(value, LegacyValue))
    fresh = await log.read_rows(
        lambda rows, position: tuple(
            value
            for value in found
            if ContextRows(rows, position).get(VALUE, *VALUE.identity(value.entry))
            is None
        )
    )
    if fresh:
        await to_thread.run_sync(store_legacy_values, context_root, fresh)
        material = "\n".join(
            f"{value.entry.python_value_id}:{value.entry.digest}" for value in fresh
        )
        command_id = derive_ingress_command_id(
            IdempotencyKey(
                f"adopt-values:{sha256(f'{context_id}\n{material}'.encode()).hexdigest()}"
            ),
            ADOPT_VALUES,
        )
        await actor.ref.ask(
            Command(
                command_id=command_id,
                name=ADOPT_VALUES,
                data=AdoptValues(
                    context_id=context_id,
                    values=tuple(value.entry for value in fresh),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=clock(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context-value-adoption"),
                    ),
                ),
            ),
            deadline=create_local_deadline(command_timeout_seconds),
        )
    if len(found) == len(read) and not keep_directory:
        await to_thread.run_sync(remove_legacy_values, context_root)


def store_legacy_values(context_root: Path, values: tuple[LegacyValue, ...]) -> None:
    store = ContentAddressedResourceStore(store_resources_root(context_root))
    for value in values:
        store.put(value.payload)


__all__ = ["adopt_legacy_values", "store_legacy_values"]
