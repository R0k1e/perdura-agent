"""Delete stored secret values that no committed state names."""

from pathlib import Path
from typing import Protocol

from anyio import to_thread
from loguru import logger
from perdura.app.context_runtime_queries import ContextCurrentPort
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_external_creation import creation_profile_binding
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import SecretRevision


class InstanceStatePort(Protocol):
    @property
    def state(self) -> InstanceState: ...


async def delete_unreferenced_secrets_once(
    backend: SecretOperationBackend,
    *,
    instance: InstanceStatePort,
    contexts: ContextCurrentPort,
    retired_receipts: Path,
) -> None:
    """Run the deletion beside a started Host, which its failure never stops."""

    try:
        await _delete_unreferenced_secrets(
            backend,
            instance=instance,
            contexts=contexts,
            retired_receipts=retired_receipts,
        )
    except Exception as error:
        logger.warning(
            "[secrets] unreferenced values are kept until the next Host start; "
            "failure={failure}",
            failure=type(error).__name__,
        )


async def _delete_unreferenced_secrets(
    backend: SecretOperationBackend,
    *,
    instance: InstanceStatePort,
    contexts: ContextCurrentPort,
    retired_receipts: Path,
) -> None:
    """Read every owner first: one that cannot be read keeps every value."""

    referenced: set[tuple[SecretBindingKey, SecretRevision]] = set()
    for entry in instance.state.contexts.entries:
        intent = entry.intent
        preparation = intent.creation_preparation
        if preparation is not None and preparation.profile is not None:
            referenced.add(
                (creation_profile_binding(intent), preparation.profile.revision)
            )
        if entry.phase is ContextProvisioningPhase.DELETING:
            continue
        # An unacknowledged Context has no committed declaration but its first.
        declarations = (
            intent.initial_declarations
            if entry.phase is ContextProvisioningPhase.INTENT
            else (await contexts.current(intent.context_id)).record.declarations
        )
        referenced.update(
            (
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(intent.context_id),
                    name=str(item.name),
                ),
                item.revision,
            )
            for item in declarations.secret_bindings
        )
    referenced.update(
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
    await to_thread.run_sync(backend.delete_unreferenced, frozenset(referenced))
    await to_thread.run_sync(lambda: retired_receipts.unlink(missing_ok=True))


__all__ = ["delete_unreferenced_secrets_once"]
