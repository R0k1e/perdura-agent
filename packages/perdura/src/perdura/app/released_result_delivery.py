"""Tell a creator what a released build's child delivered before its Host stopped.

A released build told the Context that created a workspace or child Agent
each WorkItem completion one of its Runs published, once that Run parked or
ended, as one `context.result_delivered` notice. A Run the Host stopped while
it ran had not; the upgrade marks the Inference it became, and opening the
child tells the creator here. The notice keeps the identity the released
build gave it, so one it had already told is not told again. The opener is
the one the Instance directory recorded at creation. A WorkItem the opener
delegated is left out: the end of its delegation already carries the result
and its files.

This step is removable once no store can still carry a marked Inference.
"""

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.result_delivered import (
    RECORD_CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
    DeliveredResultFile,
    RecordContextResultDelivered,
)
from perdura.kernel.context.work.publications import PublishedResult, delivery_id
from perdura.kernel.context.work.result_rows import released_results_owed
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandIdReuseDetected
from perdura.primitive.identities import CommandId, ContextId, OperationId, RunId


class DeliveredResultCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ReleasedResultDelivery:
    def __init__(
        self,
        *,
        contexts: ContextReads,
        commands: DeliveredResultCommands,
        coordinator: ContextAdmissionCoordinator,
        directory: Callable[[], ContextDirectory],
        deadline: Callable[[], LocalDeadline],
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._coordinator = coordinator
        self._directory = directory
        self._deadline = deadline
        # Deliveries already told in this process; the command identity keeps
        # a retold one idempotent after a restart.
        self._told: set[CommandId] = set()

    async def __call__(self, child_id: ContextId) -> None:
        async with self._coordinator.hold():
            entry = self._directory().entry(child_id)
            if entry is None:
                return
            opener_id, opener_run_id, operation_id = (
                entry.intent.source_operation_identity
            )
            # A Context the person or the Public API created has no opener Run.
            if opener_id is None or opener_run_id is None:
                return
            owed = await self._contexts.read(
                child_id, lambda rows: released_results_owed(rows, opener_id)
            )
            for versions in owed:
                await self._tell(
                    child_id, versions, opener_id, opener_run_id, operation_id
                )

    async def _tell(
        self,
        child_id: ContextId,
        delivered: tuple[PublishedResult, ...],
        opener_id: ContextId,
        opener_run_id: RunId,
        operation_id: OperationId,
    ) -> None:
        """One WorkItem completion publishes its file versions together."""

        completions: dict[tuple[object, ...], list[PublishedResult]] = {}
        for version in delivered:
            key = (version.work_item_id, version.occurred_at, version.title)
            completions.setdefault(key, []).append(version)
        for versions in completions.values():
            command_id = CommandId(
                derive_intent_digest(
                    "context.result.delivered",
                    str(operation_id),
                    *(str(version.ref.version_id) for version in versions),
                )
            )
            if command_id in self._told:
                continue
            command = Command(
                command_id=command_id,
                name=RECORD_CONTEXT_RESULT_DELIVERED,
                data=RecordContextResultDelivered(
                    context_id=opener_id,
                    delivered=ContextResultDelivered(
                        context_id=child_id,
                        operation_id=operation_id,
                        owner_run_id=opener_run_id,
                        title=versions[0].title,
                        files=tuple(
                            DeliveredResultFile(
                                id=delivery_id(version.ref.version_id),
                                name=version.ref.name,
                            )
                            for version in versions
                        ),
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=versions[0].occurred_at,
                ),
            )
            try:
                await self._commands.submit_held(
                    opener_id, command, deadline=self._deadline()
                )
            except CommandIdReuseDetected:
                # The released build told it with other words: it is told.
                pass
            self._told.add(command_id)


__all__ = ["ReleasedResultDelivery"]
