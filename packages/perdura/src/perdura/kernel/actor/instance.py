"""The sole Instance administration Actor and MessageLog writer."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio
from loguru import logger
from perdura.abi.notice.message import (
    Message,
    revalidate_closed_frozen_model,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.actor.domain_command import (
    CommandAuthorizationDenied,
    CommandScopeMismatch,
    LogAdvanceObserver,
    MessageScopeMismatch,
    ObserverPublishFailure,
    _decision_phase,
)
from perdura.kernel.actor.instance_current_state import (
    INSTANCE_FIELD_PARTITIONS,
    InstanceRows,
    instance_partition_rows,
    partition_row_delta,
)
from perdura.kernel.actor.ref import (
    ActorFaultedError,
    ActorMailbox,
    ActorRef,
    ActorRequest,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.transitions import INSTANCE_TRANSITIONS
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    ActorStateOwnerId,
)
from perdura.kernel.messaging.actor_state_partitions import (
    INSTANCE_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinitionRegistry,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication import (
    CommittedDefinitionInstallationFailed,
    MessageDefinitionPublicationLoader,
    install_committed_definition_publications,
    prepare_definition_publications,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLog,
    MessageLogError,
    MessageLogValidationFailed,
)
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel
from returns.result import Failure, Result


class InstanceActorShutdownFailed(RuntimeError):
    """One or more InstanceActor-owned resources failed to close."""

    def __init__(
        self,
        *,
        mailbox_error: BaseException | None,
        message_log_error: BaseException | None,
    ) -> None:
        self.mailbox_error = mailbox_error
        self.message_log_error = message_log_error
        mailbox_context = (
            "none"
            if mailbox_error is None
            else f"{type(mailbox_error).__name__}: {mailbox_error}"
        )
        message_log_context = (
            "none"
            if message_log_error is None
            else f"{type(message_log_error).__name__}: {message_log_error}"
        )
        super().__init__(
            "instance.py:InstanceActor.running: owned resource shutdown failed; "
            f"mailbox_error={mailbox_context}; "
            f"message_log_error={message_log_context}"
        )


class InstanceActor:
    """One bounded structured Actor owning the instance Command write path."""

    def __init__(
        self,
        *,
        message_log: MessageLog,
        commands: CommandDefinitionRegistry,
        message_definitions: EffectiveMessageDefinitionRegistry,
        publication_loader: MessageDefinitionPublicationLoader,
        publication_installer: CommittedMessageDefinitionInstaller,
        initial_state: InstanceState,
        observer: LogAdvanceObserver,
        mailbox_capacity: int,
        on_fault: Callable[[BaseException], None] | None = None,
    ) -> None:
        validated_initial_state = revalidate_closed_frozen_model(
            initial_state,
            model_type=InstanceState,
            location="InstanceActor.initial_state",
        )
        if not commands.is_closed:
            raise ValueError(
                "InstanceActor.__init__: CommandDefinitionRegistry must be closed"
            )
        if not isinstance(
            message_definitions,
            EffectiveMessageDefinitionRegistry,
        ):
            raise ValueError(
                "InstanceActor.__init__: expected the sole "
                "EffectiveMessageDefinitionRegistry authority"
            )
        if not isinstance(publication_loader, MessageDefinitionPublicationLoader):
            raise ValueError(
                "InstanceActor.__init__: expected a typed "
                "MessageDefinitionPublicationLoader composition capability"
            )
        if not isinstance(
            publication_installer,
            CommittedMessageDefinitionInstaller,
        ):
            raise ValueError(
                "InstanceActor.__init__: expected a private "
                "CommittedMessageDefinitionInstaller composition capability"
            )
        self._message_log = message_log
        self._commands = commands
        self._message_definitions = message_definitions
        self._publication_loader = publication_loader
        self._publication_installer = publication_installer
        self._state = validated_initial_state
        # Each partition's stored rows, read from the state when first written.
        self._rows: dict[ActorStatePartition, InstanceRows] = {}
        self._observer = observer
        self._on_fault = on_fault
        self._mailbox = ActorMailbox[Command, AppendReceipt](
            actor_name="InstanceActor",
            capacity=mailbox_capacity,
        )
        self._stopped = anyio.Event()

    @property
    def ref(self) -> ActorRef[Command, AppendReceipt]:
        return self._mailbox.ref

    @property
    def state(self) -> InstanceState:
        return self._state

    @property
    def fault_cause(self) -> BaseException | None:
        """The unrecoverable error that faulted the instance control plane.

        ``None`` while healthy. `InstanceActor.running` is opened exactly once
        for the whole process and has no supervisor, so this is the only
        surface that can tell a faulted control plane apart from a healthy
        one with no committed state yet.
        """

        return self._mailbox.fault_cause

    def _publish_log_advance(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        try:
            return self._observer.publish(through_position)
        except Exception as error:
            return Failure(
                ObserverPublishFailure(
                    location="instance.py:InstanceActor._publish_log_advance",
                    reason=f"{type(error).__name__}: {error}",
                    through_position=through_position,
                )
            )

    async def _process_request(
        self,
        request: ActorRequest[Command, AppendReceipt],
    ) -> None:
        receipt, committed = await self._commit(request.input)
        await request.reply(receipt)
        if committed:
            self._publish_log_advance(receipt.last_position)

    async def _commit(self, command: Command) -> tuple[AppendReceipt, bool]:
        """Decide one Command, write the rows it changes, and install them.

        The log facts, the changed rows of each object the facts name, and the
        Command receipt commit in one SQLite transaction; the in-process state
        changes only after that commit returns.
        """

        commands = self._commands
        validated, definition, data = commands._validated_command_parts(command)
        if definition.actor_scope is not ActorScope.INSTANCE:
            raise CommandScopeMismatch(
                "instance.py:InstanceActor._commit resolved another Actor scope; "
                f"command_id={validated.command_id!r} command_name={validated.name!r}"
            )
        fingerprint = commands._fingerprint_from_validated(validated, definition, data)
        stored = await self._message_log.read_command_receipt(validated.command_id)
        if stored is not None:
            if stored.command_fingerprint != fingerprint:
                raise CommandIdReuseDetected(
                    command_id=validated.command_id,
                    command_name=validated.name,
                    stored_fingerprint=stored.command_fingerprint,
                    requested_fingerprint=fingerprint,
                )
            return stored.receipt, False
        state = self._state
        with _decision_phase(validated):
            authorized = commands._authorize_validated(
                validated, definition, data, state
            )
        if not authorized:
            raise CommandAuthorizationDenied(
                "instance.py:InstanceActor._commit authorization denied; "
                f"command_id={validated.command_id!r} command_name={validated.name!r}"
            )
        high_water = await self._message_log.high_water()
        if high_water != state.log_position:
            raise ConcurrentWriterDetected(
                expected_position=state.log_position, actual_position=high_water
            )
        with _decision_phase(validated):
            decided = commands._decide_validated(validated, definition, data, state)
            tombstones = (
                definition.tombstones(data, state)
                if definition.tombstones is not None
                else ()
            )
            messages = tuple(self._validated_fact(message) for message in decided)
            changed = self._changed_objects(state, messages)
        publications = await prepare_definition_publications(
            messages, state, self._publication_loader, self._publication_installer
        )
        position = LogPosition(high_water + len(messages))
        resulting = revalidate_replaced_nodes(
            state.model_copy(update={**changed, "log_position": position}),
            previous=state,
            model_type=InstanceState,
            location="instance.py:InstanceActor._commit resulting state",
        )
        rows = {
            partition: instance_partition_rows(resulting, partition)
            for partition in sorted(
                {INSTANCE_FIELD_PARTITIONS[field] for field in changed},
                key=lambda item: item.value,
            )
        }
        deltas = tuple(
            delta
            for partition, resulting_rows in rows.items()
            if (
                delta := partition_row_delta(
                    partition, self._stored_rows(partition), resulting_rows
                )
            )
            is not None
        )
        receipt = await self._message_log.commit_batch(
            command_id=validated.command_id,
            command_name=validated.name,
            command_fingerprint=fingerprint,
            messages=messages,
            state_plan=ActorStateCommitPlan(
                scope=MessageScope.INSTANCE,
                owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
                expected_position=state.log_position,
                resulting_position=position,
                required_partitions=INSTANCE_STATE_PARTITIONS,
                partition_deltas=deltas,
            ),
            tombstones=tombstones,
        )
        if receipt.last_position != position:
            raise RuntimeError(
                "instance.py:InstanceActor._commit: the committed receipt "
                f"diverged from the planned position; planned={position} "
                f"committed={receipt.last_position}"
            )
        self._state = resulting
        self._rows.update(rows)
        install_committed_definition_publications(
            receipt=receipt,
            messages=messages,
            publications=publications,
            installer=self._publication_installer,
        )
        return receipt, True

    def _validated_fact(self, message: Message) -> Message:
        definition = self._message_definitions.resolve_current(message.meta.name)
        if definition.scope is not MessageScope.INSTANCE:
            raise MessageScopeMismatch(
                "instance.py:InstanceActor resolved another MessageLog scope; "
                f"message_id={message.meta.id!r} message_name={message.meta.name!r}"
            )
        payload = self._message_definitions.validate_current_payload(
            message.meta.name, message.data
        )
        return Message(meta=message.meta, data=payload)

    def _changed_objects(
        self, state: InstanceState, messages: tuple[Message, ...]
    ) -> dict[str, BaseModel]:
        """The next value of every Instance object these facts change."""

        changed: dict[str, BaseModel] = {}
        for message in messages:
            transition = INSTANCE_TRANSITIONS.get(message.meta.name)
            if transition is None:
                changed.update(self._plugin_fact_objects(state, changed, message))
                continue
            field, apply = transition
            current = changed.get(field, getattr(state, field))
            changed[field] = apply(current, message)
        return changed

    def _plugin_fact_objects(
        self,
        state: InstanceState,
        changed: dict[str, BaseModel],
        message: Message,
    ) -> dict[str, BaseModel]:
        """The Instance objects a Plugin-declared fact's own reducer replaced.

        A Plugin declares its Instance facts with a reducer over the whole
        Instance state; it runs on the state the earlier facts of this
        Command left, and every object it replaced is written like any other.
        """

        current = state.model_copy(update=changed) if changed else state
        definition = self._message_definitions.resolve_current(message.meta.name)
        reduced = InstanceState.model_validate(definition.reducer(current, message))
        return {
            field: getattr(reduced, field)
            for field in INSTANCE_FIELD_PARTITIONS
            if getattr(reduced, field) != getattr(current, field)
        }

    def _stored_rows(self, partition: ActorStatePartition) -> InstanceRows:
        stored = self._rows.get(partition)
        if stored is None:
            stored = instance_partition_rows(self._state, partition)
            self._rows[partition] = stored
        return stored

    async def _reject_buffered_requests(self, fault: BaseException) -> None:
        rejection = ActorFaultedError(
            "InstanceActor faulted and rejected a queued ask; "
            f"cause={type(fault).__name__}: {fault}"
        )
        while True:
            try:
                request = await self._mailbox.receive()
            except (anyio.EndOfStream, anyio.ClosedResourceError):
                return
            await request.fail(rejection)

    async def _serve(self) -> None:
        try:
            while True:
                try:
                    request = await self._mailbox.receive()
                except (anyio.EndOfStream, anyio.ClosedResourceError):
                    return
                try:
                    await self._process_request(request)
                except (CommandIdReuseDetected, MessageLogValidationFailed) as exc:
                    await request.fail(exc)
                except (
                    CommittedDefinitionInstallationFailed,
                    MessageLogError,
                ) as exc:
                    # Decided once, here, at the moment the fault happens:
                    # this actor is never rebuilt in its process, so this is
                    # the only place that says why the control plane died, and
                    # the owner that opened it hears it before any caller.
                    logger.error(
                        "[kernel.actor.instance] InstanceActor faulted; the "
                        "instance control plane is now permanently unavailable "
                        "for this process; exception_type={} reason={!r}",
                        type(exc).__qualname__,
                        str(exc),
                    )
                    if self._on_fault is not None:
                        self._on_fault(exc)
                    await request.fail(exc)
                    await self._mailbox.fault(exc)
                    await self._reject_buffered_requests(exc)
                    return
                except Exception as exc:
                    await request.fail(exc)
        finally:
            self._stopped.set()

    async def quiesce(self) -> None:
        """Reject new Commands and wait for every accepted Command to finish."""

        await self._mailbox.close_ingress()
        await self._stopped.wait()

    @classmethod
    @asynccontextmanager
    async def running(
        cls,
        *,
        message_log: MessageLog,
        commands: CommandDefinitionRegistry,
        message_definitions: EffectiveMessageDefinitionRegistry,
        publication_loader: MessageDefinitionPublicationLoader,
        publication_installer: CommittedMessageDefinitionInstaller,
        initial_state: InstanceState,
        observer: LogAdvanceObserver,
        mailbox_capacity: int,
        on_fault: Callable[[BaseException], None] | None = None,
    ) -> AsyncIterator[InstanceActor]:
        """Own the mailbox worker, MessageLog, and shutdown ordering.

        ``on_fault`` hears, once and before any caller, the fault that makes
        the control plane unavailable for the rest of the process.
        """

        actor: InstanceActor | None = None
        try:
            actor = cls(
                message_log=message_log,
                commands=commands,
                message_definitions=message_definitions,
                publication_loader=publication_loader,
                publication_installer=publication_installer,
                initial_state=initial_state,
                observer=observer,
                mailbox_capacity=mailbox_capacity,
                on_fault=on_fault,
            )
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(actor._serve)
                try:
                    yield actor
                finally:
                    await actor.quiesce()
        finally:
            mailbox_error: BaseException | None = None
            message_log_error: BaseException | None = None
            with anyio.CancelScope(shield=True):
                if actor is not None:
                    try:
                        await actor._mailbox.close()
                    except BaseException as exc:
                        mailbox_error = exc
                try:
                    await message_log.close()
                except BaseException as exc:
                    message_log_error = exc
            if mailbox_error is not None or message_log_error is not None:
                shutdown_error = InstanceActorShutdownFailed(
                    mailbox_error=mailbox_error,
                    message_log_error=message_log_error,
                )
                raise shutdown_error from message_log_error or mailbox_error


__all__ = ["InstanceActor"]
