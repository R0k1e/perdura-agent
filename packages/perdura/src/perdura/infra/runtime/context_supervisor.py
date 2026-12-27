"""Lazy, independently quarantined native Context writers on one Host."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Collection, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    closing,
    contextmanager,
)
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path

import anyio
from anyio import to_thread
from anyio.abc import TaskGroup, TaskStatus
from anyio.lowlevel import checkpoint_if_cancelled
from loguru import logger
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.runtime_diagnostics import (
    RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
    DamagedRow,
    SavedContentLost,
    known_context_entry,
    ready_context_entry,
    require_context_metadata_owner,
)
from perdura.app.context_builtin_upgrade import (
    ContextBuiltinSnapshot,
    builtin_snapshot,
)
from perdura.app.context_row_reads import reads_are_abandonable
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.message_log.context_row_reads import (
    ContextRowReader,
    read_context_rows,
)
from perdura.infra.persistence.message_log.schema import (
    remove_unwritten_earlier_store,
)
from perdura.infra.persistence.message_log.sqlite import (
    MessageLogStoreAlreadyExists,
    SQLiteMessageLog,
    require_whole_lookups,
)
from perdura.infra.process.exhausted_resource import (
    failure_to_try_again,
    refused_store_failure,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.abandoned_reads import AbandonedReads
from perdura.infra.runtime.context_packages import ContextPackagesUnavailable
from perdura.infra.runtime.effects.unrecorded import unrecorded_call
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.infra.runtime.store_reads import StoreReads
from perdura.infra.runtime.value_adoption import adopt_legacy_values
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import (
    CombinedLogAdvanceObserver,
    ContextChangeSubscription,
    LogAdvanceHub,
    LogAdvanceSubscription,
)
from perdura.kernel.actor.ref import ActorClosedError, ActorFaultedError
from perdura.kernel.context.actor import Committed, ContextActor
from perdura.kernel.context.command_table import ContextCommands
from perdura.kernel.context.commands import OPEN_CONTEXT, OpenContext
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    no_open_request,
)
from perdura.kernel.context.models import (
    ContextMetadata,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.plugin_commands import UpgradeContextBuiltinPlugins
from perdura.kernel.context.reads import ContextRows, KeptAnswer, StandingAnswers
from perdura.kernel.context.rows import OPERATION, ContextTransaction, context_of
from perdura.kernel.context.value_rows import committed_digests
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import (
    Command,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.log_owner import (
    LogOwnerId,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    LegacyRuntimeStateDetected,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
    MessageLogPage,
    MessageLogValidationFailed,
    MessageTimeKey,
    PositionedMessage,
    StoredRowInvalid,
    StoreRefused,
)
from perdura.kernel.messaging.row_commands import execute_command
from perdura.kernel.messaging.rows import RowReader, RowStore
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.resource.errors import ResourceContentLost
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import ValidationError
from returns.result import Failure


@dataclass(frozen=True)
class ContextActorArtifacts:
    """What every owner on this Host works with; no part belongs to one Context."""

    commands: ContextCommands
    message_definitions: EffectiveMessageDefinitionRegistry
    require_packages: Callable[[RowReader], None]
    open_request: OpenRequestReader = no_open_request


@dataclass
class _OwnerClosure:
    completed: anyio.Event
    failure: BaseException | None = None


@dataclass(slots=True)
class _KeptAnswers:
    """What the standing questions to a Context were answered.

    Only an owner writes a store while the supervisor runs, so what was answered
    at rest stands as well, until an owner opens. `current` serves until the next
    commit, which takes it away before it begins. Only a commit that ended well
    brings the next one: after a refused, cancelled or failed one every reader
    asks the store, at the longest until the owner is closed. A reader takes it
    before it reads and leaves its answer there if the rows are of the same
    position, so an answer that a commit overtook is left where nobody looks.
    Each step is one operation on one dictionary or one attribute, so readers on
    other threads need no lock.
    """

    current: StandingAnswers | None = field(default_factory=StandingAnswers)

    @contextmanager
    def committing(self) -> Iterator[Committed]:
        before, self.current = self.current, None
        after = before

        def committed(written: Collection[str], position: LogPosition) -> None:
            nonlocal after
            after = (before or StandingAnswers(position)).after(written, position)

        yield committed
        self.current = after


@dataclass
class _Owner:
    """The open writer of one Context and the log it holds."""

    actor: ContextActor
    log: SQLiteMessageLog
    rows: ContextRowReader
    # Who reads the log now. A release waits for none of them; it is refused.
    readers: int = 0


@dataclass
class _ReadStore:
    """The store of a Context, open while a request asks it without an owner."""

    rows: ContextRowReader
    readers: int = 0


class _OwnerFailurePhase(StrEnum):
    OPENING = "opening"
    COMMAND = "command"
    CLEANUP = "cleanup"


class _OpeningStep(StrEnum):
    """What an opening owner is doing, so its failure states what failed."""

    STORE = "store"
    RECORDS = "records"
    ACTOR = "actor"


_RECORD_VALIDATION_FAILURES = (
    StoreRefused,
    MessageLogDecodeFailed,
    MessageLogValidationFailed,
    StoredRowInvalid,
    ValidationError,
)

# Bytes that no row names are discarded only when they are a day older than this
# Host. No writer of this Host can have put them, even if its clock was set back.
_ABANDONED_SECONDS = 86_400.0


def _failure_chain(error: BaseException) -> tuple[BaseException, ...]:
    chain: list[BaseException] = []
    failure: BaseException | None = error
    while failure is not None and failure not in chain:
        chain.append(failure)
        failure = failure.__cause__ or failure.__context__
    return tuple(chain)


def _owner_failure(
    error: BaseException,
    phase: _OwnerFailurePhase,
    step: _OpeningStep | None,
    store: Path,
) -> ContextOwnerFailure:
    """The kind of an owner's first failure, from its exception and its step.

    A record that fails validation while the owner opens is a records failure
    whichever step read it. A cleanup that failed may still hold the store, so
    the Context is not opened again, whatever the cleanup lacked.
    """

    chain = _failure_chain(error)
    for item in chain:
        if isinstance(item, ContextRuntimeUnavailableError) and item.failure:
            return item.failure
    if phase is _OwnerFailurePhase.OPENING:
        again = refused_store_failure(error, store)
        if again is not None:
            return again
        if any(isinstance(item, _RECORD_VALIDATION_FAILURES) for item in chain):
            return ContextOwnerFailure.RECORDS_INVALID
        if step is _OpeningStep.RECORDS:
            return ContextOwnerFailure.RECORDS_INVALID
        if step is _OpeningStep.STORE:
            return ContextOwnerFailure.STORE_FAILED
    if phase is _OwnerFailurePhase.COMMAND:
        again = failure_to_try_again(error)
        if again is not None:
            return again
    if any(isinstance(item, MessageLogOperationFailed) for item in chain):
        return ContextOwnerFailure.STORE_FAILED
    return ContextOwnerFailure.OTHER


def _damaged_row(error: BaseException) -> DamagedRow | None:
    """The row whose damage caused a failure, if one did."""

    return next(
        (
            DamagedRow(item.kind, item.key)
            for item in _failure_chain(error)
            if isinstance(item, StoredRowInvalid)
        ),
        None,
    )


def _unreadable(
    context_id: ContextId, failure: ContextOwnerFailure, error: BaseException
) -> ContextRuntimeUnavailableError:
    lost = any(isinstance(item, ResourceContentLost) for item in _failure_chain(error))
    refusal = SavedContentLost if lost else ContextRuntimeUnavailableError
    return refusal(
        context_id,
        cause=ContextUnavailableCause.OWNER_FAILED,
        failure=failure,
        record=_damaged_row(error),
    )


class ContextSupervisor:
    def __init__(
        self,
        *,
        instance_root: Path,
        activity: LogAdvanceHub,
        directory: Callable[[], ContextDirectory],
        artifacts: ContextActorArtifacts,
        clock: Callable[[], OccurredAt],
        mailbox_capacity: int,
        command_timeout_seconds: float,
        shutdown_timeout_seconds: float,
        diagnostics: RuntimeDiagnosticSink,
        stop_clock: SharedStopClock | None = None,
    ) -> None:
        self._diagnostics = diagnostics
        self._instance_root = instance_root
        self._activity = activity
        self._directory = directory
        self._directories = ContextDirectories(
            instance_root=instance_root, directory=directory
        )
        self._artifacts = artifacts
        self._clock = clock
        self._abandoned_before = float(clock()) - _ABANDONED_SECONDS
        self._mailbox_capacity = mailbox_capacity
        self._command_timeout_seconds = command_timeout_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._stop_clock = stop_clock
        self._owners: dict[ContextId, _Owner] = {}
        # A hub outlives the owners that publish into it, so whoever listens to
        # a quiet Context hears the next owner as well.
        self._hubs: dict[ContextId, LogAdvanceHub] = {}
        self._last_positions: dict[ContextId, LogPosition] = {}
        self._stops: dict[ContextId, anyio.Event] = {}
        self._closures: dict[ContextId, _OwnerClosure] = {}
        self._unavailable: dict[ContextId, BaseException] = {}
        self._failures: dict[ContextId, ContextOwnerFailure] = {}
        self._opening_steps: dict[ContextId, _OpeningStep] = {}
        self._abandoned_reads = AbandonedReads()
        self._store_reads = StoreReads()
        self._read_stores: dict[ContextId, _ReadStore] = {}
        self._kept: dict[ContextId, _KeptAnswers] = {}
        self._quiescing: set[ContextId] = set()
        self._open_locks: dict[ContextId, anyio.Lock] = {}
        self._task_group: TaskGroup | None = None
        self._opened_once = False
        # Contexts whose abandoned bytes this Host has discarded.
        self._swept: set[ContextId] = set()

    def _shutdown_limit(self) -> float:
        """Seconds left for this owner on the shared stop clock.

        No clock, and a clock before the Host stop is requested, keep this
        owner's own shutdown timeout. After the stop is requested, the clock
        draws from the one unwind phase, and a spent phase is zero rather
        than a new wait.
        """

        return unwind_seconds(self._stop_clock, self._shutdown_timeout_seconds)

    def _quarantine(
        self, context_id: ContextId, error: BaseException, phase: _OwnerFailurePhase
    ) -> None:
        known = self._unavailable.get(context_id)
        step = self._opening_steps.pop(context_id, None)
        first_failure = known is None
        if known is None or (
            known is not error
            and phase is _OwnerFailurePhase.OPENING
            and self._is_tried_again(context_id)
        ):
            failure = _owner_failure(
                error, phase, step, context_store_path(self._instance_root, context_id)
            )
            # Still refused for now, whatever is lacking by then, is no new
            # failure.
            first_failure = known is None or not failure.is_tried_again
            self._unavailable[context_id] = error
            self._failures[context_id] = failure
        if known is None and self._is_tried_again(context_id):
            # Residency tries it again, and this Context's log may not advance.
            self._activity.publish_backend()
        if not first_failure and phase is not _OwnerFailurePhase.CLEANUP:
            return
        unavailable = self._unavailable_error(context_id)
        named = ", ".join(unavailable.plugins)
        if first_failure:
            # The one place the exception and its traceback are kept: the
            # diagnostic and every refusal carry only the typed cause.
            logger.opt(exception=error).error(
                "Context owner failed during {}: context_id={} cause={} "
                "failure={} plugins=[{}]",
                phase.value,
                context_id,
                unavailable.cause,
                unavailable.failure,
                named,
            )
        self._diagnostics.publish(
            RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.ERROR,
                code=RuntimeDiagnosticCode.CONTEXT_OWNER_FAILED,
                occurred_at=float(self._clock()),
                context_id=context_id,
                summary=(
                    f"Context owner failed during {phase.value}: "
                    f"{unavailable.cause}" + (f" ({named})" if named else "")
                )[:RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS],
                cause_type=type(error).__name__,
            )
        )

    def _is_tried_again(self, context_id: ContextId) -> bool:
        """Whether the owner is closed only until an opening succeeds."""

        failure = self._failures.get(context_id)
        return failure is not None and failure.is_tried_again

    async def open_again(self, context_id: ContextId) -> ContextOwnerFailure | None:
        """Open a Context whose store was refused for now, and let it rest again.

        Nothing else may ever open it, as nothing it stores waits for an owner.
        Return why it is refused still, which is stated already.
        """

        if not self._is_tried_again(context_id) or context_id in self._quiescing:
            return None
        try:
            await self._owner(self._entry(context_id))
        except ContextRuntimeUnavailableError as error:
            if not self._is_tried_again(context_id):
                raise
            return error.failure
        await self.release(context_id)
        return None

    def unavailable_owners(self) -> tuple[ContextRuntimeUnavailableError, ...]:
        """The refusal of every Context known not to open."""

        return tuple(map(self._unavailable_error, self._unavailable))

    def _unavailable_error(
        self, context_id: ContextId
    ) -> ContextRuntimeUnavailableError:
        """The typed refusal for a quarantined owner, read from its first failure."""

        failure: BaseException | None = self._unavailable[context_id]
        # A chain can lead back to an exception already read.
        seen: set[int] = set()
        while failure is not None and id(failure) not in seen:
            seen.add(id(failure))
            if isinstance(failure, ContextPackagesUnavailable):
                return ContextRuntimeUnavailableError(
                    context_id,
                    cause=ContextUnavailableCause.DEFINITION_PIN_UNAVAILABLE,
                    plugins=tuple(sorted({str(name) for name, _ in failure.packages})),
                )
            failure = failure.__cause__ or failure.__context__
        return ContextRuntimeUnavailableError(
            context_id,
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=self._failures.get(context_id, ContextOwnerFailure.OTHER),
            record=_damaged_row(self._unavailable[context_id]),
        )

    @property
    def directories(self) -> ContextDirectories:
        """The one resolver of every Context's workspace and memory directories."""
        return self._directories

    def _known_entry(self, context_id: ContextId) -> ContextDirectoryEntry:
        return known_context_entry(self._directory(), context_id)

    def require_storage_available(self) -> None:
        self._directory()

    def _entry(self, context_id: ContextId) -> ContextDirectoryEntry:
        return ready_context_entry(self._directory(), context_id)

    async def retire(self, context_id: ContextId) -> None:
        """Stop a deleting Context's owner and wait until its log is closed.

        The directory already marks the Context deleting, so no later read
        or command opens the owner again.
        """

        entry = self._directory().entry(context_id)
        if entry is None or entry.phase is not ContextProvisioningPhase.DELETING:
            if self._directory().tombstone(context_id) is None:
                raise ValueError(
                    "ContextSupervisor.retire requires a Context marked deleting; "
                    f"context_id={context_id}"
                )
        await self._close_owner(context_id)

    def reading_store(self, context_id: ContextId) -> AbstractContextManager[None]:
        """Held, on any thread, by whoever opens the Context's store itself."""

        return self._store_reads.admitted(context_id)

    async def quiesce(self, context_id: ContextId) -> None:
        """Exclude a damaged-deletion member from reopening until Host restart."""

        self._quiescing.add(context_id)
        await self._close_owner(context_id)

    async def _close_owner(self, context_id: ContextId) -> None:
        try:
            await to_thread.run_sync(
                partial(
                    self._store_reads.end,
                    context_id,
                    within_seconds=self._shutdown_limit(),
                )
            )
        except TimeoutError as error:
            raise ContextRuntimeUnavailableError(context_id) from error
        self._kept.pop(context_id, None)
        if (read := self._read_stores.pop(context_id, None)) is not None:
            await anyio.to_thread.run_sync(read.rows.close)
        async with self._open_lock(context_id):
            await self._close_owner_held(context_id)
            self._unavailable.pop(context_id, None)
            self._failures.pop(context_id, None)
        await self._close_hub(context_id)

    async def release(self, context_id: ContextId) -> bool:
        """Close the owner of a Context at rest; the next Command opens it again.

        False when a Command is queued or running, or its log is being read. The
        Context keeps its listeners, and every read answers as before.
        """

        async with self._open_lock(context_id):
            owner = self._owners.get(context_id)
            if owner is None or context_id in self._unavailable:
                # A failed owner closed its own log, and stays failed.
                return True
            if owner.readers or not owner.actor.is_quiet:
                return False
            await self._close_owner_held(context_id)
            return True

    def open_position(self, context_id: ContextId) -> LogPosition | None:
        """Up to where an open Context has committed; None when it is not open.

        It reads no store, so whoever saw this position already is done.
        """

        owner = self._owners.get(context_id)
        if owner is None or context_id in self._unavailable:
            return None
        return owner.actor.position

    def _open_lock(self, context_id: ContextId) -> anyio.Lock:
        return self._open_locks.setdefault(context_id, anyio.Lock())

    def _hub(self, context_id: ContextId) -> LogAdvanceHub:
        hub = self._hubs.get(context_id)
        if hub is None:
            hub = LogAdvanceHub(location=f"Context:{context_id}")
            self._hubs[context_id] = hub
        return hub

    async def _close_hub(self, context_id: ContextId) -> None:
        """End every subscription to a Context that commits nothing more here."""

        hub = self._hubs.pop(context_id, None)
        if hub is not None:
            await hub.aclose()

    async def _close_owner_held(self, context_id: ContextId) -> None:
        stop = self._stops.get(context_id)
        closure = self._closures.get(context_id)
        if stop is not None:
            stop.set()
        try:
            with anyio.fail_after(self._shutdown_limit()):
                if closure is not None:
                    await closure.completed.wait()
                    if closure.failure is not None:
                        raise ContextRuntimeUnavailableError(
                            context_id
                        ) from closure.failure
                await SQLiteMessageLog.await_pending_closes(
                    context_store_path(self._instance_root, context_id)
                )
        except ContextRuntimeUnavailableError:
            raise
        except Exception as error:
            raise ContextRuntimeUnavailableError(context_id) from error
        owner = self._owners.get(context_id)
        if owner is not None:
            self._last_positions[context_id] = owner.actor.position
        for owned in (
            self._owners,
            self._stops,
            self._closures,
        ):
            owned.pop(context_id, None)

    def _group(self) -> TaskGroup:
        group = self._task_group
        if group is None:
            raise ActorClosedError("ContextSupervisor lifetime is not open")
        return group

    def require_available(self, context_id: ContextId) -> None:
        """Refuse, with the cause, a Context whose owner failed or is being closed.

        A read answers from the store and does not notice either. Whoever
        decides or states that a Context can act asks this as well. An owner
        that was never opened is not known to fail.
        """

        if context_id in self._quiescing:
            raise ContextRuntimeUnavailableError(context_id)
        if context_id in self._unavailable:
            raise self._unavailable_error(context_id) from self._unavailable[context_id]

    async def _owner(self, entry: ContextDirectoryEntry) -> _Owner:
        """The open owner, opened now if there is none.

        It returns without another await, so a caller that hands it a Command at
        once cannot lose it to a release.
        """

        group = self._group()
        context_id = entry.intent.context_id
        async with self._open_lock(context_id):
            self._require_openable(context_id)
            existing = self._owners.get(context_id)
            if existing is not None and not self._stops[context_id].is_set():
                return existing
            # What a release that gave up on a slow close left, or an owner
            # whose store was refused for now.
            await self._close_owner_held(context_id)
            try:
                return await group.start(self._serve_owner, entry)
            except Exception as error:
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
                if not self._is_tried_again(context_id):
                    await self._close_hub(context_id)
                raise self._unavailable_error(context_id) from error

    def _require_openable(self, context_id: ContextId) -> None:
        """`require_available`, except that a store refused for now is asked again."""

        if context_id in self._quiescing or not self._is_tried_again(context_id):
            self.require_available(context_id)

    @asynccontextmanager
    async def _log(self, context_id: ContextId) -> AsyncIterator[SQLiteMessageLog]:
        """The Context's log, of its owner if that is open, else from its store.

        Reading opens no owner. No release closes one while its log is read.
        """

        self._group()
        self._entry(context_id)
        self._require_openable(context_id)
        owner = self._owners.get(context_id)
        if owner is not None and not self._stops[context_id].is_set():
            owner.readers += 1
            try:
                yield owner.log
            finally:
                owner.readers -= 1
            return
        with self.reading_store(context_id):
            try:
                log = await SQLiteMessageLog.open_read_only(
                    context_store_path(self._instance_root, context_id),
                    definitions=self._artifacts.message_definitions,
                    scope=MessageScope.CONTEXT,
                    owner_id=LogOwnerId(str(context_id)),
                    validate_history=False,
                )
            except (
                MessageLogOperationFailed,
                LegacyRuntimeStateDetected,
                OSError,
                MemoryError,
            ) as error:
                raise self._unread(context_id, error) from error
            except (MessageLogValidationFailed, StoreRefused) as error:
                raise _unreadable(
                    context_id, ContextOwnerFailure.RECORDS_INVALID, error
                ) from error
            try:
                yield log
            finally:
                with anyio.CancelScope(shield=True):
                    await log.close()

    @asynccontextmanager
    async def reading(self, context_id: ContextId) -> AsyncIterator[None]:
        """Open the store at most once for all that is asked of a Context meanwhile.

        Each question answers from the last commit. A delete does not wait for
        the end: it closes the store, and what is asked after it is refused.
        """

        held = self._read_stores.get(context_id)
        if held is None:
            held = _ReadStore(self._row_reader(context_id))
            self._read_stores[context_id] = held
        held.readers += 1
        try:
            yield
        finally:
            held.readers -= 1
            if not held.readers and self._read_stores.get(context_id) is held:
                del self._read_stores[context_id]
                if held.rows.is_open:
                    with anyio.CancelScope(shield=True):
                        await anyio.to_thread.run_sync(held.rows.close)
                else:
                    held.rows.close()

    def _row_reader(self, context_id: ContextId) -> ContextRowReader:
        return ContextRowReader(
            context_store_path(self._instance_root, context_id),
            context_id,
            definitions=self._artifacts.message_definitions,
        )

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Answer one question from the Context's stored rows.

        It asks no owner and opens none, so a Context that is closed, quiet or
        whose owner failed answers like any other. Whoever submitted a Command
        and got its receipt reads what that Command wrote. An unreadable store
        fails this caller alone; what the question itself raises is its answer.
        """

        entry = self._entry(context_id)
        kept = self._kept_answer(context_id, question)
        return await self._answer(entry, question) if kept is None else kept.answer

    async def _answer[AnswerT](
        self, entry: ContextDirectoryEntry, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        answer = partial(self._answer_here, entry, question)
        context_id = entry.intent.context_id
        try:
            # A read of rows waits for the runtime's own threads and store, so a
            # call that causes it has its limit whole, as in `read_at_once`.
            with outside_the_syscall_ceiling():
                if reads_are_abandonable():
                    return await self._abandoned_reads.run(context_id, answer)
                return await to_thread.run_sync(answer)
        except ContextRuntimeUnavailableError as error:
            if (
                error.failure is not None
                and error.failure.is_tried_again
                and error.context_id == context_id
                and context_id not in self._owners
            ):
                # A Context whose rows are read first is stated and tried again
                # like one whose owner was asked for first.
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
            raise

    def _answer_here[AnswerT](
        self, entry: ContextDirectoryEntry, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        context_id = entry.intent.context_id
        owner = self._owners.get(context_id)
        held = self._read_stores.get(context_id)
        call = unrecorded_call()

        def asked(stored: ContextRows) -> AnswerT:
            rows = (
                stored
                if call is None
                else stored.seen_through(partial(call.view, context_id), OPERATION.name)
            )
            try:
                require_context_metadata_owner(rows.context, entry)
            except ValueError as error:
                raise _unreadable(
                    context_id, ContextOwnerFailure.RECORDS_INVALID, error
                ) from error
            return question(rows)

        try:
            with self.reading_store(context_id):
                kept = self._kept.setdefault(context_id, _KeptAnswers())
                # Before and after its lifetime others may write the stores.
                answers = None if self._task_group is None else kept.current
                try:
                    if owner is not None:
                        return owner.rows.read(asked, answers)
                    if held is not None:
                        return held.rows.read(asked, answers)
                    return read_context_rows(
                        context_store_path(self._instance_root, context_id),
                        context_id,
                        asked,
                        definitions=self._artifacts.message_definitions,
                        answers=answers,
                    )
                except (StoredRowInvalid, StoreRefused):
                    # What was read before the damage must not hide it.
                    kept.current = None
                    raise
        except MessageLogDecodeFailed as error:
            raise _unreadable(
                context_id, ContextOwnerFailure.RECORDS_INVALID, error
            ) from error
        except (MessageLogOperationFailed, LegacyRuntimeStateDetected) as error:
            raise self._unread(context_id, error) from error
        except (OSError, MemoryError) as error:
            if failure_to_try_again(error) is None:
                # What the question itself raised.
                raise
            raise self._unread(context_id, error) from error
        except (StoredRowInvalid, StoreRefused) as error:
            raise _unreadable(
                context_id, ContextOwnerFailure.RECORDS_INVALID, error
            ) from error

    def _unread(
        self, context_id: ContextId, error: BaseException
    ) -> ContextRuntimeUnavailableError:
        store = context_store_path(self._instance_root, context_id)
        return _unreadable(
            context_id,
            refused_store_failure(error, store) or ContextOwnerFailure.STORE_FAILED,
            error,
        )

    async def now(self, context_id: ContextId) -> ContextNow:
        return await self.read(context_id, context_now)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        return self.read_at_once(context_id, context_now)

    def _kept_answer[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> KeptAnswer[AnswerT] | None:
        """The answer to a standing question that no commit has touched since."""

        kept = self._kept.get(context_id)
        if kept is None or (answers := kept.current) is None:
            return None
        # A call that no commit carries yet sees itself among the operations.
        besides = None if unrecorded_call() is None else OPERATION.name
        return answers.find(question, besides=besides)

    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """`read`, for a decision that must not let anything happen between.

        It reads on the thread that asks. It waits for no writer.
        """

        entry = self._entry(context_id)
        kept = self._kept_answer(context_id, question)
        if kept is not None:
            return kept.answer
        with outside_the_syscall_ceiling():
            return self._answer_here(entry, question)

    async def read_builtin_snapshot(
        self, context_id: ContextId
    ) -> ContextBuiltinSnapshot:
        """What Host start reads of a Context before any owner opens.

        A Context whose store does not read, or whose packages are gone, is
        unavailable from here on: one at rest gets no owner that would find out.
        One of whose rows only the snapshot needs is refused here, and opens.
        """

        self._group()
        entry = self._entry(context_id)
        async with self._open_lock(context_id):
            self.require_available(context_id)
            try:
                # A lost lookup would hide the work that asks for an owner.
                await to_thread.run_sync(
                    require_whole_lookups,
                    context_store_path(self._instance_root, context_id),
                )
                await self._answer(entry, self._artifacts.require_packages)
            except Exception as error:
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
                raise self._unavailable_error(context_id) from error
            return await self._answer(entry, builtin_snapshot)

    async def repin_builtins(
        self, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        """Commit one Builtin re-pin Command while owning the sole writer.

        Host start calls this before any owner of the Context is resident, so
        the commit replaces no live writer and no executing composition.
        """

        self._group()
        entry = self._entry(context_id)
        if (
            type(command.data) is not UpgradeContextBuiltinPlugins
            or command.data.context_id != context_id
        ):
            raise ValueError("Builtin management requires its exact upgrade Command")

        def begin(
            rows: RowStore, position: LogPosition, _command: Command
        ) -> ContextTransaction:
            tx = ContextTransaction(rows, position)
            require_context_metadata_owner(tx.context, entry)
            return tx

        async with self._open_lock(context_id):
            if context_id in self._owners or context_id in self._unavailable:
                raise RuntimeError(
                    f"Builtin re-pin requires an owner that has not opened: {context_id}"
                )
            # Host shutdown cannot interrupt the commit halfway.
            with anyio.CancelScope(shield=True):
                log = await self._open_log(entry)
                try:
                    committed = await execute_command(
                        log, self._artifacts.commands, command, begin
                    )
                finally:
                    await log.close()
                await SQLiteMessageLog.await_pending_closes(
                    context_store_path(self._instance_root, context_id)
                )
                return committed.receipt

    @property
    def message_definitions(self) -> EffectiveMessageDefinitionRegistry:
        """Every Message a Context log holds, the same for all of them."""

        return self._artifacts.message_definitions

    async def request_close_reconciliation(self, context_id: ContextId) -> None:
        position = await self.read(context_id, lambda rows: rows.position)
        self._activity.publish_for_context(context_id, position).unwrap()

    def wake_observers(self, context_id: ContextId) -> None:
        """Reconcile this Context when a transport changes without a commit."""
        position = self.open_position(context_id)
        if position is not None and (hub := self._hubs.get(context_id)) is not None:
            hub.publish(position).unwrap()

    def publish_live_hint(self, context_id: ContextId) -> None:
        """Tell readers a Context's live facts moved without a commit.

        Its reads change while its log does not, as when the model request of
        its live Step waits to be retried.
        """

        owner = self._owners.get(context_id)
        position = (
            self._last_positions.get(context_id)
            if owner is None
            else owner.actor.position
        )
        if position is None:
            return
        published = self._activity.publish_for_context(context_id, position)
        if isinstance(published, Failure):
            # A closed hub has no reader left to tell.
            logger.debug(
                "Live hint not published | location={} context_id={} reason={}",
                "ContextSupervisor.publish_live_hint",
                context_id,
                published.failure().reason,
            )

    def subscribe_activity(self) -> LogAdvanceSubscription:
        self._group()
        return self._activity.subscribe()

    def subscribe_changes(self) -> ContextChangeSubscription:
        self._group()
        return self._activity.subscribe_changes()

    def invalidate_backend(self) -> None:
        self._group()
        self._activity.publish_backend().unwrap()

    def subscribe(self, context_id: ContextId) -> LogAdvanceSubscription:
        """Hear every commit of a Context, whether or not its owner is open now."""

        self._group()
        self._entry(context_id)
        self._require_openable(context_id)
        return self._hub(context_id).subscribe()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        if (call := unrecorded_call()) is not None:
            await call.record_before(
                command, partial(self._submit_to_owner, deadline=deadline)
            )
        return await self._submit_to_owner(context_id, command, deadline=deadline)

    async def _submit_to_owner(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        owner = await self._owner(self._entry(context_id))
        try:
            return await owner.actor.ref.ask(command, deadline=deadline)
        except StoredRowInvalid as error:
            raise _unreadable(
                context_id, ContextOwnerFailure.RECORDS_INVALID, error
            ) from error
        except (
            MessageLogOperationFailed,
            ActorFaultedError,
            OSError,
            MemoryError,
        ) as error:
            # Nothing of the Command was kept, and the sender reads what was
            # missing instead of a failed owner.
            failure = failure_to_try_again(error)
            if failure is None:
                raise
            raise _unreadable(context_id, failure, error) from error

    async def message(self, context_id: ContextId, message_id: MessageId) -> Message:
        positioned = await self.get_message(context_id, message_id)
        if positioned is None:
            raise LookupError(f"Context Message does not exist: {message_id}")
        return positioned[2]

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        async with self._log(context_id) as log:
            return await log.read_command_receipt(command_id)

    async def read_history(
        self, context_id: ContextId, *, after: LogPosition, limit: int
    ) -> MessageHistoryPage:
        async with self._log(context_id) as log:
            return await log.read_history(after=after, limit=limit)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        async with self._log(context_id) as log:
            return await log.get(message_id)

    async def get_messages(
        self, context_id: ContextId, message_ids: tuple[MessageId, ...]
    ) -> Mapping[MessageId, PositionedMessage]:
        async with self._log(context_id) as log:
            return await log.get_many(message_ids)

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        async with self._log(context_id) as log:
            return await log.read_after(position, limit=limit)

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        async with self._log(context_id) as log:
            return await log.read_by_name(name, after=after, limit=limit)

    async def read_named_before_time(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        limit: int,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        async with self._log(context_id) as log:
            return await log.read_named_before_time(
                name,
                high_water=high_water,
                before=before,
                limit=limit,
                not_before=not_before,
            )

    async def ensure_context(self, entry: ContextDirectoryEntry) -> MessageId:
        self._group()
        committed = self._known_entry(entry.intent.context_id)
        if (
            committed.intent != entry.intent
            or committed.provisioning_message_id != entry.provisioning_message_id
        ):
            raise ValueError(
                "Context store requires its exact committed Instance intent"
            )
        # Opening the owner of a new Context creates its store.
        await self._owner(committed)
        metadata = await self._answer(committed, context_of)
        if (
            metadata.provisioning_message_id != entry.provisioning_message_id
            or metadata.parent_context_id != entry.intent.parent_context_id
        ):
            raise ValueError(
                "Existing Context does not belong to the provisioning intent"
            )
        if metadata.opened_message_id is not None:
            return metadata.opened_message_id
        roots = self._directories.roots(metadata.context_id)
        for directory in (
            roots.shared,
            *((roots.workspace,) if entry.intent.workspace_folder is None else ()),
        ):
            make_directories(directory)
        command_id = derive_downstream_command_id(
            entry.provisioning_message_id, OPEN_CONTEXT
        )
        # Taken again: an owner that nothing asks may be released meanwhile.
        owner = await self._owner(committed)
        await owner.actor.ref.ask(
            Command(
                command_id=command_id,
                name=OPEN_CONTEXT,
                data=OpenContext(
                    context_id=metadata.context_id,
                    provisioning_message_id=entry.provisioning_message_id,
                    initial_responsible=entry.intent.initial_responsible,
                    parent_endpoint=entry.intent.parent_endpoint,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context-provisioning"),
                    ),
                ),
            ),
            deadline=create_local_deadline(self._command_timeout_seconds),
        )
        opened = (await self._answer(committed, context_of)).opened_message_id
        if opened is None:
            raise ValueError("Context opening committed no acknowledgement")
        return opened

    async def _open_log(self, entry: ContextDirectoryEntry) -> SQLiteMessageLog:
        """The Context's store, created with its first rows if it has none yet."""

        intent = entry.intent
        path = context_store_path(self._instance_root, intent.context_id)
        owner_id = LogOwnerId(str(intent.context_id))
        if entry.phase is ContextProvisioningPhase.INTENT:
            context = ContextMetadata(
                context_id=intent.context_id,
                parent_context_id=intent.parent_context_id,
                layer=intent.layer,
                title=intent.title,
                title_source=intent.title_source,
                instructions=intent.instructions,
                creation_requires_activation=intent.creation_preparation is not None,
                provisioning_message_id=entry.provisioning_message_id,
            )
            await to_thread.run_sync(remove_unwritten_earlier_store, path)
            try:
                return await SQLiteMessageLog.create_exclusive(
                    path,
                    definitions=self._artifacts.message_definitions,
                    scope=MessageScope.CONTEXT,
                    owner_id=owner_id,
                    first_rows=lambda rows: write_first_rows(
                        ContextTransaction(rows, LogPosition(0)),
                        context,
                        intent.initial_declarations,
                        workspace_grants=intent.initial_workspace_grants,
                        resources=intent.initial_resources,
                    ),
                )
            except MessageLogStoreAlreadyExists:
                pass
        return await SQLiteMessageLog.open(
            path,
            definitions=self._artifacts.message_definitions,
            scope=MessageScope.CONTEXT,
            owner_id=owner_id,
            validate_history=False,
            existing_only=True,
        )

    async def _discard_abandoned(
        self, entry: ContextDirectoryEntry, log: SQLiteMessageLog
    ) -> None:
        """Discard the bytes an earlier Host put for a fact it never committed."""

        context_id = entry.intent.context_id
        if context_id in self._swept:
            return
        try:
            named = await log.read_rows(
                lambda rows, position: committed_digests(ContextRows(rows, position))
            )
        except StoredRowInvalid as error:
            # A row that does not read may name any of them.
            logger.warning(
                "Abandoned bytes are kept: context_id={} reason={}", context_id, error
            )
            return
        # The Instance names an external creation's input in this Context's
        # store before any fact of the Context does.
        preparation = entry.intent.creation_preparation
        if preparation is not None and preparation.input.digest is not None:
            named |= {ResourceDigest(preparation.input.digest)}
        store = ContentAddressedResourceStore(
            context_resources_root(self._instance_root, context_id)
        )
        await to_thread.run_sync(
            partial(
                store.reconcile_unpublished,
                (),
                indexed_digests=named,
                put_before=self._abandoned_before,
            )
        )
        self._swept.add(context_id)

    async def _serve_owner(
        self, entry: ContextDirectoryEntry, *, task_status: TaskStatus[_Owner]
    ) -> None:
        context_id = entry.intent.context_id

        def admitted(rows: RowStore, position: LogPosition) -> LogPosition:
            held = ContextRows(rows, position)
            require_context_metadata_owner(held.context, entry)
            self._artifacts.require_packages(held)
            return position

        store = context_store_path(self._instance_root, context_id)
        # An opening may write what no Command does.
        kept = self._kept.setdefault(context_id, _KeptAnswers())
        kept.current = None
        self._opening_steps[context_id] = _OpeningStep.STORE
        log = await self._open_log(entry)
        stop = anyio.Event()
        closure = _OwnerClosure(completed=anyio.Event())
        self._closures[context_id] = closure
        started = False
        log_closed = False

        def quarantine(error: BaseException) -> None:
            stop.set()
            self._quarantine(context_id, error, _OwnerFailurePhase.COMMAND)

        try:
            self._opening_steps[context_id] = _OpeningStep.RECORDS
            position = await log.read_rows(admitted)
            await log.validate_typed_history()
            await self._discard_abandoned(entry, log)
            self._opening_steps[context_id] = _OpeningStep.ACTOR
            actor = ContextActor(
                context_id=context_id,
                message_log=log,
                position=position,
                commands=self._artifacts.commands,
                observer=CombinedLogAdvanceObserver(
                    self._hub(context_id), self._activity.scoped(context_id)
                ),
                on_fault=quarantine,
                mailbox_capacity=self._mailbox_capacity,
                shutdown_timeout_seconds=self._shutdown_timeout_seconds,
                stop_clock=self._stop_clock,
                open_request=self._artifacts.open_request,
                committing=kept.committing,
            )
            async with actor.running():
                try:
                    # A version switch that fails returns to stores that
                    # still name the retired directory.
                    await adopt_legacy_values(
                        actor,
                        log,
                        context_id,
                        store.parent,
                        clock=self._clock,
                        command_timeout_seconds=self._command_timeout_seconds,
                        keep_directory=instance_upgrade_snapshot_root(
                            self._instance_root
                        ).exists(),
                    )
                except ActorClosedError:
                    # A stop ended the actor under the adoption, which the next
                    # opening repeats. It is no failure of this owner.
                    await checkpoint_if_cancelled()
                    raise
                # Closed before the log, which removes its files when it is last.
                kept.current = StandingAnswers(actor.position)
                with closing(self._row_reader(context_id)) as rows:
                    owner = _Owner(actor, log, rows)
                    self._owners[context_id] = owner
                    self._stops[context_id] = stop
                    if self._task_group is None:
                        # The lifetime ended while this owner opened, and told
                        # only the owners it knew to stop.
                        stop.set()
                    self._opening_steps.pop(context_id, None)
                    if self._unavailable.pop(context_id, None) is not None:
                        logger.info(
                            "Context opens again: context_id={} after={}",
                            context_id,
                            self._failures.pop(context_id),
                        )
                    started = True
                    task_status.started(owner)
                    await stop.wait()
            log_closed = True
        except anyio.get_cancelled_exc_class() as error:
            if anyio.current_effective_deadline() == float("-inf"):
                raise
            self._quarantine(
                context_id,
                error,
                _OwnerFailurePhase.CLEANUP if started else _OwnerFailurePhase.OPENING,
            )
            if not started:
                raise ContextRuntimeUnavailableError(context_id) from error
            logger.error(
                "Context owner cleanup cancelled: context_id={} error={}",
                context_id,
                error,
            )
        except Exception as error:
            self._quarantine(
                context_id,
                error,
                _OwnerFailurePhase.CLEANUP if started else _OwnerFailurePhase.OPENING,
            )
            if not started:
                raise
            logger.error(
                "Context owner stopped: context_id={} error={}", context_id, error
            )
        finally:
            with anyio.CancelScope(shield=True):
                if not log_closed:
                    try:
                        with anyio.fail_after(self._shutdown_limit()):
                            await log.close()
                    except (Exception, anyio.get_cancelled_exc_class()) as error:
                        closure.failure = error
                        self._quarantine(context_id, error, _OwnerFailurePhase.CLEANUP)
                        logger.error(
                            "Context owner cleanup failed: context_id={} error={}",
                            context_id,
                            error,
                        )
                if context_id in self._unavailable and not self._is_tried_again(
                    context_id
                ):
                    await self._close_hub(context_id)
                if closure.failure is not None:
                    kept.current = None
                elif kept.current is None:
                    kept.current = StandingAnswers()
                closure.completed.set()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextSupervisor]:
        if self._opened_once:
            raise RuntimeError("ContextSupervisor has already owned its lifetime")
        self._opened_once = True
        try:
            async with anyio.create_task_group() as group:
                self._task_group = group
                try:
                    yield self
                finally:
                    for stop in self._stops.values():
                        stop.set()
                    self._task_group = None
                    self._kept.clear()
        finally:
            with anyio.CancelScope(shield=True):
                for context_id in tuple(self._hubs):
                    await self._close_hub(context_id)
