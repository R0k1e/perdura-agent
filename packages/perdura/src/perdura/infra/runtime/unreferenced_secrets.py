"""Delete stored secret values that no committed state names."""

import asyncio
from functools import partial
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from loguru import logger
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_reads import off_the_event_loop
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_external_creation import creation_profile_binding
from perdura.kernel.context.now import ContextNow
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.primitive.identities import ContextId, SecretRevision


class InstanceStatePort(Protocol):
    @property
    def state(self) -> InstanceRows: ...


class ContextDeclarationsPort(Protocol):
    async def now(self, context_id: ContextId) -> ContextNow: ...


type _Reference = tuple[SecretBindingKey, SecretRevision]


async def delete_left_secrets(
    backend: SecretOperationBackend,
    *,
    instance: InstanceStatePort,
    contexts: ContextDeclarationsPort,
) -> None:
    """Delete, for the Host's life, each value a write left bound nowhere.

    A write leaves a value once its command has settled or can no longer commit,
    so committed state read afterwards is the answer.
    """

    loop = asyncio.get_running_loop()
    arrived = asyncio.Event()

    def tell() -> None:
        loop.call_soon_threadsafe(arrived.set)

    backend.tell_of_left(tell)
    try:
        while True:
            arrived.clear()
            while (left := backend.next_left()) is not None:
                try:
                    await _delete_left(backend, left, instance, contexts)
                except Exception as error:
                    logger.warning(
                        "[secrets] a value its write left is kept until the next "
                        "Host start; failure={failure}",
                        failure=type(error).__name__,
                    )
            await arrived.wait()
    finally:
        backend.tell_of_left(None)


async def _delete_left(
    backend: SecretOperationBackend,
    left: _Reference,
    instance: InstanceStatePort,
    contexts: ContextDeclarationsPort,
) -> None:
    mark = backend.unused(*left)
    if mark is None:
        # The write that still uses the value leaves it in turn, or binds it.
        return
    if left in await _references(instance, contexts, only=left[0]):
        return
    await to_thread.run_sync(backend.delete_unused, *left, mark, abandon_on_cancel=True)


async def delete_unreferenced_secrets_once(
    backend: SecretOperationBackend,
    *,
    instance: InstanceStatePort,
    contexts: ContextDeclarationsPort,
    retired_receipts: Path,
) -> None:
    """Run the deletion beside a started Host, which its failure never stops."""

    try:
        # Every owner is read first: one that cannot be read keeps every value.
        referenced = await _references(instance, contexts)
        await off_the_event_loop(partial(backend.delete_unreferenced, referenced))
        await to_thread.run_sync(lambda: retired_receipts.unlink(missing_ok=True))
    except Exception as error:
        logger.warning(
            "[secrets] unreferenced values are kept until the next Host start; "
            "failure={failure}",
            failure=type(error).__name__,
        )


async def _references(
    instance: InstanceStatePort,
    contexts: ContextDeclarationsPort,
    *,
    only: SecretBindingKey | None = None,
) -> frozenset[_Reference]:
    """Every value committed state names, or those under one binding."""

    named: set[_Reference] = set()
    for entry in instance.state.contexts.entries:
        intent = entry.intent
        preparation = intent.creation_preparation
        if preparation is not None and preparation.profile is not None:
            named.add((creation_profile_binding(intent), preparation.profile.revision))
        if entry.phase is ContextProvisioningPhase.DELETING or (
            only is not None
            and (only.owner_kind, only.owner_id)
            != (SecretBindingOwnerKind.CONTEXT, str(intent.context_id))
        ):
            continue
        # An unacknowledged Context has no committed declaration but its first.
        bindings = (
            intent.initial_declarations.secret_bindings
            if entry.phase is ContextProvisioningPhase.INTENT
            else (
                await contexts.now(intent.context_id)
            ).record.declarations.secret_bindings
        )
        named.update(
            (
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(intent.context_id),
                    name=str(item.name),
                ),
                item.revision,
            )
            for item in bindings
        )
    named.update(
        (
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id=str(LOCAL_INSTANCE_ID),
                name=str(item.name),
            ),
            item.revision,
        )
        for item in instance.state.settings.secret_bindings
    )
    return frozenset(named)


__all__ = ["delete_left_secrets", "delete_unreferenced_secrets_once"]
