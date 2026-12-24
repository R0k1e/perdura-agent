"""Adopt a Context's retired value directories into its content-addressed store.

Runs once when a Context's owner first opens after its store was upgraded:
each complete value of `python-values/` is put in the store, one adoption fact
indexes the values the index lacks, and the directory is removed. Each step is
safe to repeat, so an owner stopped part way adopts the same values on its
next open; once the directory is gone, an open does nothing.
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
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.python_value_repository import (
    LegacyValue,
    legacy_values,
    legacy_values_root,
    remove_legacy_values,
)
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.value_commands import ADOPT_VALUES, AdoptValues
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OccurredAt, RuntimeComponentId


async def adopt_legacy_values(
    actor: ContextActor,
    context_root: Path,
    *,
    clock: Callable[[], OccurredAt],
    command_timeout_seconds: float,
) -> None:
    if not legacy_values_root(context_root).exists():
        return
    # Loading history first lets the owner discard unpublished bytes before
    # this puts any.
    state = await actor.complete_state()
    found = await to_thread.run_sync(legacy_values, context_root)
    fresh = tuple(value for value in found if not state.value_index.holds(value.entry))
    if fresh:
        await to_thread.run_sync(store_legacy_values, context_root, fresh)
        context_id = state.record.context_id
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
    await to_thread.run_sync(remove_legacy_values, context_root)


def store_legacy_values(context_root: Path, values: tuple[LegacyValue, ...]) -> None:
    store = ContentAddressedResourceStore(store_resources_root(context_root))
    for value in values:
        store.put(value.payload)


__all__ = ["adopt_legacy_values", "store_legacy_values"]
