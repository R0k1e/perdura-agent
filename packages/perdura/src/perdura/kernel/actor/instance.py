"""The sole Instance administration Actor and MessageLog writer."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio
from loguru import logger
from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.actor.domain_command import (
    LogAdvanceObserver,
    ObserverPublishFailure,
    _process_domain_command,
    retain_reduced_state,
)
from perdura.kernel.actor.instance_current_state import plan_instance_state_commit
from perdura.kernel.actor.ref import (
    ActorFaultedError,
    ActorMailbox,
    ActorRef,
    ActorRequest,
)
from perdura.kernel.actor.state import InstanceState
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
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    MessageLog,
    MessageLogError,
    MessageLogValidationFailed,
)
from perdura.primitive.identities import LogPosition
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

    def _install_state(self, state: InstanceState) -> None:
        self._state = state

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
        receipt, committed = await _process_domain_command(
            command=request.input,
            state=self._state,
            state_type=InstanceState,
            installed_position=self._state.log_position,
            actor_scope=ActorScope.INSTANCE,
            message_scope=MessageScope.INSTANCE,
            commands=self._commands,
            message_definitions=self._message_definitions,
            publication_loader=self._publication_loader,
            publication_installer=self._publication_installer,
            message_log=self._message_log,
            state_commit_planner=plan_instance_state_commit,
            reduced_message_projector=retain_reduced_state,
            install_state=self._install_state,
        )
        await request.reply(receipt)
        if committed is not None:
            self._publish_log_advance(committed.receipt.last_position)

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
