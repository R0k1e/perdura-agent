"""One bounded canonical-command writer for a durable Context."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from functools import partial

import anyio
from anyio import to_thread
from loguru import logger
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.actor.domain_command import (
    CommittedDomainBatch,
    CommittedLogAdvanceObserver,
    DomainCommandResult,
    LogAdvanceObserver,
    _process_domain_command,
)
from perdura.kernel.actor.ref import (
    ActorFaultedError,
    ActorMailbox,
    ActorRef,
    ActorRequest,
)
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.reducer import retain_message_index
from perdura.kernel.context.current_state import (
    assemble_context_state,
    assemble_current_context_state,
    carry_context_state_keys,
    plan_context_state_commit,
    prepare_context_state_keys,
)
from perdura.kernel.context.history_not_loaded import (
    ContextHistoryNotLoaded,
    MessageNotLoaded,
)
from perdura.kernel.context.inference_reading import historical_open_runs
from perdura.kernel.context.loop_attribution import loop_work_of
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.unread_configuration import (
    RunConfigurationNotRead,
    StoredRunConfigurationInvalid,
    UnreadRunConfiguration,
    configuration_digest,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinitionRegistry,
)
from perdura.kernel.messaging.command_refusal import (
    CommandDecisionRefused,
    CommandRefusal,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication import (
    MessageDefinitionPublicationLoader,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    MessageLog,
)
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.run.change_names import committed_change_names
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import MessageId, OperationId, RunId
from returns.result import Failure

# How long a loaded history stays after the owner last served anything.
HISTORY_IDLE_SECONDS = 60.0
# How many Messages a view decided on may hold past its selection, posted or
# read by id, before its owner selects it again from the store.
HELD_GROWTH_BEFORE_RESELECTION = 256


class ContextActor:
    def __init__(
        self,
        *,
        message_log: MessageLog,
        initial_state: ContextState,
        commands: CommandDefinitionRegistry,
        message_definitions: EffectiveMessageDefinitionRegistry,
        publication_loader: MessageDefinitionPublicationLoader,
        publication_installer: CommittedMessageDefinitionInstaller,
        observer: LogAdvanceObserver,
        on_fault: Callable[[BaseException], None],
        mailbox_capacity: int,
        shutdown_timeout_seconds: float,
        stop_clock: SharedStopClock | None = None,
        history_loaded: Callable[[ContextState], Awaitable[None]] | None = None,
        history_load_slots: anyio.Semaphore | None = None,
        history_idle_seconds: float | None = None,
        read_run_configuration: Callable[[str], Awaitable[ResolvedContext]]
        | None = None,
        read_message: Callable[
            [MessageId], Awaitable[Mapping[int, PostedCommunicationMessage]]
        ]
        | None = None,
    ) -> None:
        if not commands.is_closed:
            raise ValueError("ContextActor requires a closed Command registry")
        if shutdown_timeout_seconds <= 0:
            raise ValueError("ContextActor shutdown timeout must be positive")
        if not isinstance(initial_state, ContextState):
            raise TypeError("ContextActor requires a validated ContextState")
        self._state = initial_state
        if not isinstance(initial_state, CurrentContextState):
            self._prepare_writer_indexes(initial_state)
        self._history_loaded = history_loaded
        self._read_run_configuration = read_run_configuration
        self._read_message = read_message
        self._history_load_slots = history_load_slots or anyio.Semaphore(1)
        # A loaded history is dropped once the Context has asked nothing of its
        # owner for this long and nothing of it runs.
        self._history_idle_seconds = (
            HISTORY_IDLE_SECONDS
            if history_idle_seconds is None
            else history_idle_seconds
        )
        self._history_loaded_at: float | None = None
        # Held while history loads and while a Command runs, so a load never
        # installs over a newer committed state.
        self._writer = anyio.Lock()
        if str(message_log.owner_id) != str(initial_state.record.context_id):
            raise ValueError("ContextActor log belongs to another Context")
        self._message_log = message_log
        self._commands = commands
        self._message_definitions = message_definitions
        self._publication_loader = publication_loader
        self._publication_installer = publication_installer
        self._observer = observer
        self._on_fault = on_fault
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._stop_clock = stop_clock
        self._mailbox = ActorMailbox[Command, AppendReceipt](
            actor_name=f"ContextActor:{initial_state.record.context_id}",
            capacity=mailbox_capacity,
        )
        self._stopped = anyio.Event()
        self._started = False

    @property
    def ref(self) -> ActorRef[Command, AppendReceipt]:
        return self._mailbox.ref

    @property
    def state(self) -> ContextState:
        """A current view, the history with the held Messages, or everything.

        Commands are decided on the history with only the held Messages; a
        reader that walks every Message asks for the complete state, as it
        does of a current view.
        """

        return self._resident

    @property
    def _resident(self) -> ContextState:
        if self._mailbox.fault_cause is not None:
            raise ActorFaultedError(
                "Context owner is unavailable"
            ) from self._mailbox.fault_cause
        return self._state

    async def complete_state(self) -> ContextState:
        """The complete state, loading the Context's history on first use."""

        state = self._resident
        if state.holds_whole_history:
            return state
        async with self._writer:
            return await self._complete_locked()

    async def load_history(self) -> None:
        """Hold the history, with at least the held Messages, for the idle time."""

        async with self._writer:
            await self._decision_locked()
            self._history_loaded_at = anyio.current_time()

    async def _complete_locked(self) -> ContextState:
        """Every partition and every Message, loaded once and kept."""

        if self._resident.holds_whole_history:
            return self._resident
        return await self._load_locked(self._message_log.read_complete_state)

    async def _decision_locked(self) -> ContextState:
        """What a Command is decided on: the history, with the held Messages.

        A view that holds only some Messages decides like the complete state:
        a decision that reads one it lacks stops, the owner reads that one by
        id, and decides again (`_commit`). Only a decision that walks every
        Message loads them all.
        """

        if not isinstance(self._resident, CurrentContextState):
            return self._resident
        return await self._load_locked(self._message_log.read_decision_state)

    async def _load_locked(
        self, read: Callable[[], Awaitable[ActorCurrentStateMaterialization]]
    ) -> ContextState:
        current = self._resident
        # Limit the lifetime of loaded materializations across Context owners.
        # The writer stays held, and cancellation joins the worker before a
        # following caller can retry the unpublished load.
        async with self._history_load_slots:
            materialization = await read()
            complete = await to_thread.run_sync(assemble_context_state, materialization)
        if isinstance(current, CurrentContextState):
            # Messages read by id since the view was selected are in the
            # loaded state anyway, or not held by it.
            if complete.current_view() != current.selected_view():
                raise ValueError("Context history does not extend its current state")
        elif complete.log_position != current.log_position:
            raise ValueError("Context history does not extend its loaded state")
        # What was read for a query or a decision stays read.
        for configuration in {
            id(run.configuration): run.configuration
            for run in legacy_runs.retained_runs(current)
            if not isinstance(run.configuration, UnreadRunConfiguration)
        }.values():
            complete = complete.with_read_configuration(configuration)
        native_digests = {
            item.configuration_ref.sha256 for item in current.code_runs.admissions
        }
        for configuration in current.run_configurations():
            if configuration_digest(configuration) in native_digests:
                complete = complete.with_inference_configuration(configuration)
        self._prepare_writer_indexes(complete)
        if self._history_loaded is not None:
            await self._history_loaded(complete)
        self._state = complete
        self._history_loaded_at = anyio.current_time()
        return complete

    async def read_run(self, run_id: RunId) -> RunRecord:
        """One Run with its configuration, reading that from the store if needed.

        Raises `StoredRunConfigurationInvalid` when the store holds none that
        reads. Only this read fails then.
        """

        run = run_by_id(self._resident, run_id)
        if not isinstance(run.configuration, UnreadRunConfiguration):
            return run
        async with self._writer:
            await self._read_configuration_locked(run.configuration.sha256)
            return run_by_id(self._resident, run_id)

    async def read_message(
        self, message_id: MessageId
    ) -> PostedCommunicationMessage | None:
        """One Message by identity, reading it from the store if the view lacks it.

        None when the Context has no such Message. The view also takes what it
        holds with that Message: its reply parents and, for an interaction
        request, its responses (`held_with`). What was read stays read until
        the owner next selects its current view.
        """

        try:
            return self._resident.communication.find_message(message_id)
        except MessageNotLoaded:
            pass
        if self._read_message is None:
            raise MessageNotLoaded(message_id)
        async with self._writer:
            try:
                return self._resident.communication.find_message(message_id)
            except MessageNotLoaded:
                pass
            await self._read_message_locked(message_id)
            return self._resident.communication.find_message(message_id)

    async def _read_message_locked(self, message_id: MessageId) -> None:
        """Hold one Message read by id, or know the Context has none."""

        if self._read_message is None:
            raise MessageNotLoaded(message_id)
        held = await self._read_message(message_id)
        previous = self._resident
        if not held:
            state = previous.with_absent_message(message_id)
        else:
            found = [item for item in held.values() if item.message_id == message_id]
            if len(found) != 1:
                raise ValueError("A stored Message has another identity")
            state = previous
            for order, item in sorted(held.items()):
                state = state.with_read_message(item, order)
        carry_context_state_keys(previous, state)
        self._state = state

    async def read_inference_configuration(
        self, inference_id: OperationId
    ) -> ResolvedContext:
        """Read the exact configuration named by a committed Inference."""
        admission = self._resident.code_runs.inference_admission(inference_id)
        if admission is None:
            raise LookupError("Inference does not belong to this Context")
        digest = admission.configuration_ref.sha256
        try:
            return self._resident.inference_configuration(digest)
        except StoredRunConfigurationInvalid:
            pass
        async with self._writer:
            try:
                return self._resident.inference_configuration(digest)
            except StoredRunConfigurationInvalid:
                if self._read_run_configuration is None:
                    raise
            try:
                configuration = await self._read_run_configuration(digest)
            except ValueError as error:
                raise StoredRunConfigurationInvalid(digest) from error
            self._state = self._resident.with_inference_configuration(configuration)
            return self._resident.inference_configuration(digest)

    async def _read_configuration_locked(self, digest: str) -> None:
        if self._read_run_configuration is None:
            raise RunConfigurationNotRead(digest)
        try:
            configuration = await self._read_run_configuration(digest)
        except ValueError as error:
            self._state = self._resident.with_lost_configuration(digest)
            raise StoredRunConfigurationInvalid(
                f"The configuration of an ended Run of Context "
                f"{self._state.record.context_id} cannot be read: {error}"
            ) from error
        self._state = self._resident.with_read_configuration(configuration)

    async def _release_idle_history(self) -> None:
        """Return to current state when the loaded history has gone unused.

        Code may still run: each of its calls loads the history again
        (`load_history`), and the Operation of a call that runs on is current.
        """

        async with self._writer:
            state = self._state
            loaded_at = self._history_loaded_at
            if (
                isinstance(state, CurrentContextState)
                or loaded_at is None
                or anyio.current_time() - loaded_at < self._history_idle_seconds
                or state.code_runs.active_inference() is not None
                or historical_open_runs(state)
                or legacy_steps.has_active_step(state)
            ):
                return
            self._state = (
                state.current_view()
                if state.holds_whole_history
                else await self._stored_view_locked(state)
            )
            self._history_loaded_at = None

    async def _stored_view_locked(self, state: ContextState) -> CurrentContextState:
        """The current view the store selects for the state this owner holds.

        A view decided on holds what was posted or read since its selection,
        which only the store selects among again.
        """

        materialization = await self._message_log.read_current_state()
        stored = await to_thread.run_sync(
            assemble_current_context_state, materialization
        )
        if stored.log_position != state.log_position:
            raise ValueError("Context store moved past its owner")
        return stored

    async def _reselect_held_locked(self) -> None:
        """Bound the Messages a view decided on holds past its selection."""

        state = self._state
        held = state.communication.held
        if (
            isinstance(state, CurrentContextState)
            or held is None
            or held.posted + len(held.read) <= HELD_GROWTH_BEFORE_RESELECTION
        ):
            return
        stored = await self._stored_view_locked(state)
        self._state = state.model_copy(update={"communication": stored.communication})

    @staticmethod
    def _prepare_writer_indexes(state: ContextState) -> None:
        state.prepare_execution_indexes()
        prepare_context_state_keys(state)

    @property
    def fault_cause(self) -> BaseException | None:
        return self._mailbox.fault_cause

    def _install_state(self, state: ContextState) -> None:
        retain_message_index(state.communication)
        self._state = state

    async def _process(self, request: ActorRequest[Command, AppendReceipt]) -> None:
        async with self._writer:
            receipt, committed = await self._commit(request.input)
            if committed is not None:
                await self._reselect_held_locked()
        await request.reply(receipt)
        self._publish(committed)

    async def _commit(self, command: Command) -> DomainCommandResult:
        """Decide and commit one Command.

        A decision is pure and cannot read the store. One that needs the
        configuration of an ended Run stops before anything is written, and is
        made again once that configuration is read. One that can go on without a
        lost configuration does; any other is refused with the cause.

        The same holds for history: a decision on a view that lacks a Message
        is made again once that Message is read by id, and one that needs
        every Message once they are all loaded.
        """

        read: dict[str, StoredRunConfigurationInvalid | None] = {}
        messages: set[MessageId] = set()
        while True:
            try:
                return await self._decide_and_commit(command)
            except MessageNotLoaded as missing:
                if missing.message_id in messages or self._read_message is None:
                    await self._load_all_or_refuse(missing)
                else:
                    messages.add(missing.message_id)
                    await self._read_message_locked(missing.message_id)
            except ContextHistoryNotLoaded as missing:
                await self._load_all_or_refuse(missing)
            except RunConfigurationNotRead as missing:
                if missing.digest in read:
                    if (lost := read[missing.digest]) is not None:
                        raise CommandDecisionRefused(str(lost)) from lost
                    raise
                read[missing.digest] = None
                try:
                    await self._read_configuration_locked(missing.digest)
                except StoredRunConfigurationInvalid as error:
                    read[missing.digest] = error

    async def _load_all_or_refuse(self, missing: ContextHistoryNotLoaded) -> None:
        if self._resident.holds_whole_history:
            raise CommandDecisionRefused(str(missing)) from missing
        await self._complete_locked()

    async def _decide_and_commit(self, command: Command) -> DomainCommandResult:
        return await _process_domain_command(
            command=command,
            state=self._state,
            state_type=ContextState,
            installed_position=self._state.log_position,
            actor_scope=ActorScope.CONTEXT,
            message_scope=MessageScope.CONTEXT,
            commands=self._commands,
            message_definitions=self._message_definitions,
            publication_loader=self._publication_loader,
            publication_installer=self._publication_installer,
            message_log=self._message_log,
            state_commit_planner=partial(
                plan_context_state_commit,
                owner_id=self._message_log.owner_id,
            ),
            install_state=self._install_state,
            reduced_message_projector=finish_context_message,
            prepare_state_for_new_command=self._decision_locked,
        )

    def _publish(self, committed: CommittedDomainBatch | None) -> None:
        if committed is not None:
            try:
                published = (
                    self._observer.publish_committed(
                        committed.receipt.last_position,
                        committed_change_names(
                            message for _, _, message in committed.frames
                        ),
                    )
                    if isinstance(self._observer, CommittedLogAdvanceObserver)
                    else self._observer.publish(committed.receipt.last_position)
                )
            except Exception as error:
                logger.warning("Context log advance observer failed: {}", error)
            else:
                if isinstance(published, Failure):
                    logger.warning(
                        "Context log advance observer failed: {}", published.failure()
                    )

    async def _serve(self) -> None:
        with loop_work_of(self._state.record.context_id):
            await self._serve_requests()

    async def _serve_requests(self) -> None:
        try:
            while True:
                try:
                    with anyio.move_on_after(self._history_idle_seconds) as idle:
                        request = await self._mailbox.receive()
                except (anyio.EndOfStream, anyio.ClosedResourceError):
                    return
                if idle.cancelled_caught:
                    await self._release_idle_history()
                    continue
                try:
                    await self._process(request)
                    if self._history_loaded_at is not None:
                        self._history_loaded_at = anyio.current_time()
                except (CommandIdReuseDetected, CommandRefusal) as error:
                    # A refusal is raised before anything is appended, so the
                    # owner's state is untouched and only the request fails.
                    await request.fail(error)
                except Exception as error:
                    try:
                        self._on_fault(error)
                    except Exception as notification_error:
                        logger.error(
                            "Context quarantine observer failed: {}", notification_error
                        )
                    await self._mailbox.fault(error)
                    return
        finally:
            self._stopped.set()

    def _shutdown_timeout(
        self, deadline: LocalDeadline | None
    ) -> tuple[float, LocalDeadline | None]:
        """Seconds for the next shielded shutdown step.

        Without a Host clock this keeps one local deadline so a later step
        receives only what the first step left. With a clock, each step reads
        the shared unwind allowance. A spent allowance is a zero timeout, not
        a rejected deadline.
        """

        if self._stop_clock is None:
            if deadline is None:
                deadline = create_local_deadline(self._shutdown_timeout_seconds)
            return deadline.remaining_seconds(anyio.current_time()), deadline
        return (
            max(0.0, self._stop_clock.unwind_allowance(self._shutdown_timeout_seconds)),
            deadline,
        )

    async def quiesce(self) -> None:
        await self._mailbox.close_ingress()
        if self._stop_clock is None:
            timeout = self._shutdown_timeout_seconds
        else:
            timeout = max(
                0.0,
                self._stop_clock.unwind_allowance(self._shutdown_timeout_seconds),
            )
        with anyio.fail_after(timeout):
            await self._stopped.wait()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextActor]:
        if self._started:
            raise ValueError("ContextActor lifetime can only be opened once")
        self._started = True
        shutdown_deadline: LocalDeadline | None = None
        try:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(self._serve)
                try:
                    yield self
                finally:
                    timeout, shutdown_deadline = self._shutdown_timeout(
                        shutdown_deadline
                    )
                    with anyio.fail_after(timeout, shield=True):
                        await self.quiesce()
        finally:
            timeout, _deadline = self._shutdown_timeout(shutdown_deadline)
            with anyio.fail_after(timeout, shield=True):
                try:
                    await self._mailbox.close()
                finally:
                    await self._message_log.close()
