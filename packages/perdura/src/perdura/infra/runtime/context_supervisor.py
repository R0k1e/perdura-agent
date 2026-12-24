"""Lazy, independently quarantined native Context writers on one Host."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Protocol

import anyio
from anyio import to_thread
from anyio.abc import TaskGroup, TaskStatus
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.context_resources import ContextResourceGrant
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
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.runtime_diagnostics import (
    RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import (
    ContextRuntimeUnavailableError,
    known_context_entry,
    ready_context_entry,
    require_context_metadata_owner,
    require_context_store_owner,
)
from perdura.app.context_builtin_upgrade import ContextBuiltinSnapshot
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.infra.persistence.context.layout import (
    ContextDirectories,
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.message_log.current_state_record import (
    CurrentStateRecordMissing,
    read_current_state_partitions,
    read_current_state_record,
)
from perdura.infra.persistence.message_log.held_messages import read_held_message
from perdura.infra.persistence.message_log.run_configuration import (
    read_stored_run_configuration,
)
from perdura.infra.persistence.message_log.sqlite import (
    MessageLogStoreAlreadyExists,
    SQLiteMessageLog,
)
from perdura.infra.plugin.message_definition_package import (
    ContextDefinitionPinUnavailable,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.infra.runtime.stored_messages import SupervisedStoredMessages
from perdura.infra.runtime.value_adoption import adopt_legacy_values
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.domain_command import _process_domain_command
from perdura.kernel.actor.log_advance import (
    CombinedLogAdvanceObserver,
    ContextChangeSubscription,
    LogAdvanceHub,
    LogAdvanceSubscription,
)
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.code_run_state import InferenceExecution, InferencePhase
from perdura.kernel.context.commands import OPEN_CONTEXT, OpenContext
from perdura.kernel.context.current_state import (
    assemble_context_state,
    assemble_current_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
    read_context_metadata,
)
from perdura.kernel.context.models import (
    ContextMetadata,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.partitions.configuration import (
    CONTEXT_RUN_CONFIGURATION,
    CONTEXT_RUN_CONFIGURATION_PART,
)
from perdura.kernel.context.partitions.declaration import (
    CONTEXT_DEFINITION_PIN,
    CONTEXT_PERMISSION_RULE,
    CONTEXT_PLUGIN_BINDING,
    CONTEXT_PLUGIN_CONFIGURATION,
    CONTEXT_PLUGIN_DISABLEMENT,
    CONTEXT_RESOURCE_GRANT,
    CONTEXT_SECRET_BINDING,
)
from perdura.kernel.context.partitions.inference import CONTEXT_INFERENCE_ADMISSION
from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_RUN,
    CONTEXT_STEP,
    legacy_kinds_except,
)
from perdura.kernel.context.partitions.metadata import CONTEXT_METADATA
from perdura.kernel.context.partitions.operation_history import CONTEXT_OPERATION
from perdura.kernel.context.partitions.work import CONTEXT_WORK_ITEM
from perdura.kernel.context.plugin_commands import UpgradeContextBuiltinPlugins
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
    actor_state_record_key,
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
    StartupMessageDefinitionLoader,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    ActorCurrentStateInvalid,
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
)
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.run.configuration_parts import restored_configurations
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.kernel.run.projections import StepProjectionFacts
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    WorkItemId,
)
from pydantic import ValidationError
from returns.result import Failure


@dataclass(frozen=True)
class ContextActorArtifacts:
    commands: CommandDefinitionRegistry
    message_definitions: EffectiveMessageDefinitionRegistry
    publication_loader: StartupMessageDefinitionLoader
    publication_installer: CommittedMessageDefinitionInstaller


class ContextActorArtifactsFactory(Protocol):
    async def build(self) -> ContextActorArtifacts: ...


@dataclass
class _OwnerClosure:
    completed: anyio.Event
    failure: BaseException | None = None


class _OwnerFailurePhase(StrEnum):
    OPENING = "opening"
    COMMAND = "command"
    CLEANUP = "cleanup"


class _OpeningStep(StrEnum):
    """What an opening owner is doing, so its failure states what failed."""

    STORE = "store"
    RECORDS = "records"
    PLUGINS = "plugins"
    ACTOR = "actor"


_RECORD_VALIDATION_FAILURES = (
    ActorCurrentStateInvalid,
    MessageLogDecodeFailed,
    MessageLogValidationFailed,
    ValidationError,
)


def _failure_chain(error: BaseException) -> tuple[BaseException, ...]:
    chain: list[BaseException] = []
    failure: BaseException | None = error
    while failure is not None and failure not in chain:
        chain.append(failure)
        failure = failure.__cause__ or failure.__context__
    return tuple(chain)


def _owner_failure(
    error: BaseException, phase: _OwnerFailurePhase, step: _OpeningStep | None
) -> ContextOwnerFailure:
    """The kind of an owner's first failure, from its exception and its step.

    A record that fails validation while the owner opens is a records failure
    whichever step read it, a Plugin's definition loader included.
    """

    chain = _failure_chain(error)
    if phase is _OwnerFailurePhase.OPENING:
        if any(isinstance(item, _RECORD_VALIDATION_FAILURES) for item in chain):
            return ContextOwnerFailure.RECORDS_INVALID
        if step is _OpeningStep.RECORDS:
            return ContextOwnerFailure.RECORDS_INVALID
        if step is _OpeningStep.PLUGINS:
            return ContextOwnerFailure.PLUGIN_FAILED
        if step is _OpeningStep.STORE:
            return ContextOwnerFailure.STORE_FAILED
    if any(isinstance(item, MessageLogOperationFailed) for item in chain):
        return ContextOwnerFailure.STORE_FAILED
    return ContextOwnerFailure.OTHER


def _unreadable(
    context_id: ContextId, failure: ContextOwnerFailure
) -> ContextRuntimeUnavailableError:
    return ContextRuntimeUnavailableError(
        context_id, cause=ContextUnavailableCause.OWNER_FAILED, failure=failure
    )


class ContextSupervisor:
    def __init__(
        self,
        *,
        instance_root: Path,
        activity: LogAdvanceHub,
        directory: Callable[[], ContextDirectory],
        artifacts: ContextActorArtifactsFactory,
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
        self._mailbox_capacity = mailbox_capacity
        self._command_timeout_seconds = command_timeout_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._stop_clock = stop_clock
        self._actors: dict[ContextId, ContextActor] = {}
        self._logs: dict[ContextId, SQLiteMessageLog] = {}
        self._owner_artifacts: dict[ContextId, ContextActorArtifacts] = {}
        self._hubs: dict[ContextId, LogAdvanceHub] = {}
        self._stops: dict[ContextId, anyio.Event] = {}
        self._closures: dict[ContextId, _OwnerClosure] = {}
        self._unavailable: dict[ContextId, BaseException] = {}
        self._failures: dict[ContextId, ContextOwnerFailure] = {}
        self._opening_steps: dict[ContextId, _OpeningStep] = {}
        # What a store without an open owner states. Only its owner and the
        # Builtin re-pin write it, so it holds until either one runs; every
        # Inference lists the Workspaces, the closed ones included.
        self._unopened_metadata: dict[ContextId, ContextMetadata] = {}
        self._stored_grants: dict[ContextId, tuple[ContextResourceGrant, ...]] = {}
        self._quiescing: set[ContextId] = set()
        self._open_locks: dict[ContextId, anyio.Lock] = {}
        self._task_group: TaskGroup | None = None
        self._opened_once = False
        self._history_loads: dict[ContextId, int] = {}
        self._state_load_slots = anyio.Semaphore(1)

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
        first_failure = context_id not in self._unavailable
        self._unavailable.setdefault(context_id, error)
        step = self._opening_steps.pop(context_id, None)
        if first_failure:
            self._failures[context_id] = _owner_failure(error, phase, step)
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

    def _unavailable_error(
        self, context_id: ContextId
    ) -> ContextRuntimeUnavailableError:
        """The typed refusal for a quarantined owner, read from its first failure."""

        failure: BaseException | None = self._unavailable[context_id]
        # A chain can lead back to an exception already read.
        seen: set[int] = set()
        while failure is not None and id(failure) not in seen:
            seen.add(id(failure))
            if isinstance(failure, ContextDefinitionPinUnavailable):
                return ContextRuntimeUnavailableError(
                    context_id,
                    cause=ContextUnavailableCause.DEFINITION_PIN_UNAVAILABLE,
                    plugins=tuple(sorted({str(name) for name, _ in failure.pins})),
                )
            failure = failure.__cause__ or failure.__context__
        return ContextRuntimeUnavailableError(
            context_id,
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=self._failures.get(context_id, ContextOwnerFailure.OTHER),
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

    async def quiesce(self, context_id: ContextId) -> None:
        """Exclude a damaged-deletion member from reopening until Host restart."""

        self._quiescing.add(context_id)
        await self._close_owner(context_id)

    async def _close_owner(self, context_id: ContextId) -> None:
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            await self._close_owner_held(context_id)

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
        for owned in (
            self._actors,
            self._logs,
            self._owner_artifacts,
            self._hubs,
            self._stops,
            self._closures,
            self._unavailable,
            self._failures,
            self._unopened_metadata,
        ):
            owned.pop(context_id, None)

    def _group(self) -> TaskGroup:
        group = self._task_group
        if group is None:
            raise ActorClosedError("ContextSupervisor lifetime is not open")
        return group

    async def _owner(self, entry: ContextDirectoryEntry) -> ContextActor:
        group = self._group()
        context_id = entry.intent.context_id
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            if context_id in self._quiescing:
                raise ContextRuntimeUnavailableError(context_id)
            if context_id in self._unavailable:
                raise self._unavailable_error(context_id) from self._unavailable[
                    context_id
                ]
            existing = self._actors.get(context_id)
            if existing is not None:
                return existing
            self._unopened_metadata.pop(context_id, None)
            try:
                return await group.start(self._serve_owner, entry)
            except Exception as error:
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
                raise self._unavailable_error(context_id) from error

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
        if context_id in self._quiescing:
            raise ContextRuntimeUnavailableError(context_id)

        def asked(rows: ContextRows) -> AnswerT:
            try:
                require_context_metadata_owner(rows.context, entry)
            except ValueError as error:
                raise _unreadable(
                    context_id, ContextOwnerFailure.RECORDS_INVALID
                ) from error
            return question(rows)

        try:
            return await to_thread.run_sync(
                partial(
                    read_context_rows,
                    context_store_path(self._instance_root, context_id),
                    context_id,
                    asked,
                )
            )
        except MessageLogOperationFailed as error:
            raise _unreadable(context_id, ContextOwnerFailure.STORE_FAILED) from error
        except (StoredRowInvalid, ActorCurrentStateInvalid) as error:
            raise _unreadable(
                context_id, ContextOwnerFailure.RECORDS_INVALID
            ) from error

    async def now(self, context_id: ContextId) -> ContextNow:
        """Who the Context is and what it declares, read when it is asked."""

        return await self.read(context_id, context_now)

    async def snapshot(self, context_id: ContextId) -> ContextState:
        """The complete state: loads the Context's history on its first read."""
        actor = await self._owner(self._entry(context_id))
        return await actor.complete_state()

    async def current(self, context_id: ContextId) -> ContextState:
        """Current state, without loading history the owner has not loaded.

        It is a `CurrentContextState` until a read or a Command loads the
        history: a Command loads it with only the held Messages, a read of
        every Message the complete state.
        """
        return (await self._owner(self._entry(context_id))).state

    async def read_run(self, context_id: ContextId, run_id: RunId) -> RunRecord:
        """One Run with its configuration, which an ended Run holds unread."""
        return await (await self._owner(self._entry(context_id))).read_run(run_id)

    async def read_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PostedCommunicationMessage | None:
        """One Message by identity; a current view reads one it lacks from the store.

        None when the Context has no such Message.
        """
        return await (await self._owner(self._entry(context_id))).read_message(
            message_id
        )

    async def stored_messages(
        self, context_id: ContextId, *, through: int
    ) -> StoredMessageReads:
        """Paged reads of a Context's stored Messages whose order is below `through`.

        A query over a current view reads the Messages it lacks through these,
        never by loading the complete state.
        """
        await self._owner(self._entry(context_id))
        return SupervisedStoredMessages(
            context_store_path(self._instance_root, context_id),
            context_id=context_id,
            through=through,
        )

    async def read_inference_configuration(
        self, context_id: ContextId, inference_id: OperationId
    ) -> ResolvedContext:
        actor = await self._owner(self._entry(context_id))
        return await actor.read_inference_configuration(inference_id)

    async def read_startup_lifecycle(self, context_id: ContextId) -> ContextLifecycle:
        """Read the recorded lifecycle for startup reconciliation without opening an owner."""
        return (await self.read_routing_metadata(context_id)).lifecycle

    async def read_routing_metadata(self, context_id: ContextId) -> ContextMetadata:
        """Read current owner metadata without opening a Context for inference."""
        self._group()
        entry = self._entry(context_id)
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            if context_id in self._quiescing:
                raise ContextRuntimeUnavailableError(context_id)
            if context_id in self._unavailable:
                raise self._unavailable_error(context_id) from self._unavailable[
                    context_id
                ]
            actor = self._actors.get(context_id)
            if actor is not None:
                return actor.state.record
            kept = self._unopened_metadata.get(context_id)
            if kept is not None:
                return kept
            try:
                materialization = await to_thread.run_sync(
                    partial(
                        read_current_state_partitions,
                        context_store_path(self._instance_root, context_id),
                        scope=MessageScope.CONTEXT,
                        partitions=(CONTEXT_METADATA.partition,),
                    )
                )
                metadata = read_context_metadata(materialization)
                require_context_metadata_owner(metadata, entry)
            except Exception as error:
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
                raise self._unavailable_error(context_id) from error
            self._unopened_metadata[context_id] = metadata
            return metadata

    async def read_secret_bindings(
        self, context_id: ContextId
    ) -> tuple[InstanceSecretBinding, ...]:
        """Read the committed secret bindings without opening the Context's owner.

        A failure is the caller's alone: it leaves the Context available.
        """
        entry = self._entry(context_id)
        materialization = await to_thread.run_sync(
            partial(
                read_current_state_partitions,
                context_store_path(self._instance_root, context_id),
                scope=MessageScope.CONTEXT,
                partitions=(
                    CONTEXT_METADATA.partition,
                    CONTEXT_SECRET_BINDING.partition,
                ),
            )
        )
        require_context_metadata_owner(read_context_metadata(materialization), entry)
        return CONTEXT_SECRET_BINDING.payloads(materialization)

    async def read_resource_grants(
        self, context_id: ContextId
    ) -> tuple[ContextResourceGrant, ...]:
        """Read whom the Context shares its resources with, without opening its owner.

        Every inference asks this of every Context. Only an owner changes the
        records, so one read serves until the owner opens. A failure is the
        caller's alone: it leaves the Context available.
        """
        entry = self._entry(context_id)
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            if context_id in self._quiescing:
                raise ContextRuntimeUnavailableError(context_id)
            if context_id in self._unavailable:
                raise self._unavailable_error(context_id) from self._unavailable[
                    context_id
                ]
            actor = self._actors.get(context_id)
            if actor is not None:
                return actor.state.record.declarations.resource_grants
            stored = self._stored_grants.get(context_id)
            if stored is None:
                try:
                    materialization = await to_thread.run_sync(
                        partial(
                            read_current_state_partitions,
                            context_store_path(self._instance_root, context_id),
                            scope=MessageScope.CONTEXT,
                            partitions=(
                                CONTEXT_METADATA.partition,
                                CONTEXT_RESOURCE_GRANT.partition,
                            ),
                        )
                    )
                    require_context_metadata_owner(
                        read_context_metadata(materialization), entry
                    )
                    stored = CONTEXT_RESOURCE_GRANT.payloads(materialization)
                except Exception as error:
                    raise ContextRuntimeUnavailableError(context_id) from error
                self._stored_grants[context_id] = stored
            return stored

    async def read_work_end(
        self, context_id: ContextId, work_item_id: WorkItemId
    ) -> MessageId | None:
        """Read the fact that last ended a WorkItem, without opening its owner.

        None when the item has not ended or its record does not name the fact.
        """
        entry = self._entry(context_id)
        actor = self._actors.get(context_id)
        if actor is not None:
            item = actor.state.work.get(work_item_id)
            return None if item is None else item.terminal_message_id
        try:
            materialization = await to_thread.run_sync(
                partial(
                    read_current_state_partitions,
                    context_store_path(self._instance_root, context_id),
                    scope=MessageScope.CONTEXT,
                    partitions=(
                        CONTEXT_METADATA.partition,
                        CONTEXT_WORK_ITEM.partition,
                    ),
                )
            )
            require_context_metadata_owner(
                read_context_metadata(materialization), entry
            )
        except Exception as error:
            raise ContextRuntimeUnavailableError(context_id) from error
        return next(
            (
                item.terminal_message_id
                for item in CONTEXT_WORK_ITEM.payloads(materialization)
                if item.work_item_id == work_item_id
            ),
            None,
        )

    async def read_current_operation(
        self, context_id: ContextId, operation_id: OperationId
    ) -> NativeOperationRecord:
        await self._owner(self._entry(context_id))
        try:
            record = await to_thread.run_sync(
                partial(
                    read_current_state_record,
                    context_store_path(self._instance_root, context_id),
                    scope=MessageScope.CONTEXT,
                    owner_id=ActorStateOwnerId(str(context_id)),
                    partition=CONTEXT_OPERATION.partition,
                    record_key=actor_state_record_key(str(operation_id)),
                )
            )
        except CurrentStateRecordMissing as error:
            raise LookupError(
                f"No Operation with operation_id={operation_id!r}"
            ) from error
        operation = CONTEXT_OPERATION.decode_record(record)
        if operation.context_id != context_id:
            raise ValueError("Operation belongs to another Context")
        return operation

    async def read_replay_step(
        self, context_id: ContextId, step_id: StepId
    ) -> StepProjectionFacts:
        await self._owner(self._entry(context_id))
        record = await to_thread.run_sync(
            partial(
                read_current_state_record,
                context_store_path(self._instance_root, context_id),
                scope=MessageScope.CONTEXT,
                owner_id=ActorStateOwnerId(str(context_id)),
                partition=CONTEXT_STEP.partition,
                record_key=CONTEXT_STEP.key(str(step_id)),
            )
        )
        step = CONTEXT_STEP.decode_record(record)
        if step.context_id != context_id:
            raise ValueError("Replay Step belongs to another Context")
        return step

    def history_loads(self, context_id: ContextId) -> int:
        """How many times this Host loaded the Context's history.

        Zero while the Context runs on its current state; a read or a
        Command that needs the history loads it once for the owner's life.
        """
        return self._history_loads.get(context_id, 0)

    async def read_receipt_work(
        self, context_id: ContextId, through: LogPosition
    ) -> ReceiptWorkHistory | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_receipt_work(through)

    async def read_receipt_buckets(
        self, context_id: ContextId, through: LogPosition
    ) -> ReceiptBuckets | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_receipt_buckets(through)

    async def receipt_message_positions(
        self,
        context_id: ContextId,
        through: LogPosition,
        identities: tuple[MessageId, ...],
    ) -> dict[MessageId, int]:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].message_positions(
            identities, through=through
        )

    async def read_builtin_snapshot(
        self, context_id: ContextId
    ) -> ContextBuiltinSnapshot:
        """What Host start reads of a Context before any owner opens.

        The owner reads the same records when it opens, so a Context whose
        records do not read is unavailable from here on.
        """

        self._group()
        entry = self._entry(context_id)
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            if context_id in self._unavailable:
                raise self._unavailable_error(context_id) from self._unavailable[
                    context_id
                ]
            try:
                return await self._stored_builtin_snapshot(context_id, entry)
            except Exception as error:
                self._opening_steps[context_id] = (
                    _OpeningStep.STORE
                    if isinstance(error, (LegacyRuntimeStateDetected, sqlite3.Error))
                    else _OpeningStep.RECORDS
                )
                self._quarantine(context_id, error, _OwnerFailurePhase.OPENING)
                raise self._unavailable_error(context_id) from error

    async def _stored_builtin_snapshot(
        self, context_id: ContextId, entry: ContextDirectoryEntry
    ) -> ContextBuiltinSnapshot:
        materialization = await to_thread.run_sync(
            partial(
                read_current_state_partitions,
                context_store_path(self._instance_root, context_id),
                scope=MessageScope.CONTEXT,
                partitions=(
                    CONTEXT_METADATA.partition,
                    CONTEXT_PLUGIN_BINDING.partition,
                    CONTEXT_PLUGIN_CONFIGURATION.partition,
                    CONTEXT_PLUGIN_DISABLEMENT.partition,
                    CONTEXT_DEFINITION_PIN.partition,
                    CONTEXT_RUN.partition,
                    CONTEXT_INFERENCE_ADMISSION.partition,
                ),
                unread_kinds={
                    CONTEXT_RUN.partition: legacy_kinds_except(CONTEXT_RUN.kind)
                },
            )
        )
        metadata = read_context_metadata(materialization)
        require_context_metadata_owner(metadata, entry)
        root = materialization.root
        if root is None:
            raise ValueError("Builtin snapshot requires a Context current-state root")
        unfinished = tuple(
            run
            for run in CONTEXT_RUN.payloads(materialization)
            if run.phase not in SETTLED_RUN_PHASES
        )
        inference = next(
            (
                admission
                for admission in CONTEXT_INFERENCE_ADMISSION.payloads(materialization)
                if admission.lifecycle is not None
                and admission.lifecycle.phase is InferencePhase.QUEUED
            ),
            None,
        )
        configurations = await self._unfinished_configurations(
            context_id, has_unfinished=bool(unfinished) or inference is not None
        )
        return ContextBuiltinSnapshot(
            metadata=metadata,
            log_position=root.position,
            bindings=CONTEXT_PLUGIN_BINDING.payloads(materialization),
            configurations=CONTEXT_PLUGIN_CONFIGURATION.payloads(materialization),
            disabled_plugins=tuple(
                item.name
                for item in CONTEXT_PLUGIN_DISABLEMENT.payloads(materialization)
            ),
            definition_pins=CONTEXT_DEFINITION_PIN.payloads(materialization),
            unfinished_runs=tuple(
                run.hydrate(configurations[run.configuration_ref.sha256])
                for run in unfinished
            ),
            unfinished_inference=None
            if inference is None
            else InferenceExecution(
                admission=inference,
                configuration=configurations[inference.configuration_ref.sha256],
            ),
        )

    async def _unfinished_configurations(
        self, context_id: ContextId, *, has_unfinished: bool
    ) -> dict[str, ResolvedContext]:
        if not has_unfinished:
            return {}
        materialization = await to_thread.run_sync(
            partial(
                read_current_state_partitions,
                context_store_path(self._instance_root, context_id),
                scope=MessageScope.CONTEXT,
                # The store reads the configurations the unfinished Runs and
                # the unfinished Inference name, so it reads their records too.
                partitions=(
                    CONTEXT_RUN.partition,
                    CONTEXT_INFERENCE_ADMISSION.partition,
                    CONTEXT_RUN_CONFIGURATION.partition,
                    CONTEXT_RUN_CONFIGURATION_PART.partition,
                ),
                unread_kinds={
                    CONTEXT_RUN.partition: legacy_kinds_except(CONTEXT_RUN.kind)
                },
            )
        )
        return restored_configurations(
            CONTEXT_RUN_CONFIGURATION.payloads(materialization),
            CONTEXT_RUN_CONFIGURATION_PART.payloads(materialization),
        )

    async def read_stored_permission_rules(
        self, context_id: ContextId
    ) -> tuple[ContextMetadata, tuple[ObjectPermissionRule, ...]]:
        self._group()
        entry = self._entry(context_id)
        materialization = await to_thread.run_sync(
            partial(
                read_current_state_partitions,
                context_store_path(self._instance_root, context_id),
                scope=MessageScope.CONTEXT,
                partitions=(
                    CONTEXT_METADATA.partition,
                    CONTEXT_PERMISSION_RULE.partition,
                ),
            )
        )
        metadata = read_context_metadata(materialization)
        require_context_metadata_owner(metadata, entry)
        rules = CONTEXT_PERMISSION_RULE.payloads(materialization)
        if any(rule.owner_context_id != metadata.context_id for rule in rules):
            raise ValueError("Persisted permission rule belongs to another Context")
        return metadata, rules

    async def read_stored_state(self, context_id: ContextId) -> CurrentContextState:
        """Read intact current state without opening executable contributions.

        It holds no history: its readers use declarations and current records.
        """

        self._group()
        entry = self._entry(context_id)
        artifacts = await self._artifacts.build()
        log, materialization = await SQLiteMessageLog.open_read_only_with_state(
            context_store_path(self._instance_root, context_id),
            definitions=artifacts.message_definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(str(context_id)),
            validate_history=False,
        )
        try:
            async with self._state_load_slots:
                state = await to_thread.run_sync(
                    assemble_current_context_state, materialization
                )
            require_context_store_owner(state, entry)
            return state
        finally:
            with anyio.CancelScope(shield=True):
                await log.close()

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
        opening = self._open_locks.setdefault(context_id, anyio.Lock())
        async with opening:
            if context_id in self._actors or context_id in self._unavailable:
                raise RuntimeError(
                    f"Builtin re-pin requires an owner that has not opened: {context_id}"
                )
            self._unopened_metadata.pop(context_id, None)
            # Host shutdown cannot interrupt the commit halfway.
            with anyio.CancelScope(shield=True):
                artifacts = await self._artifacts.build()
                log = await SQLiteMessageLog.open(
                    context_store_path(self._instance_root, context_id),
                    definitions=artifacts.message_definitions,
                    scope=MessageScope.CONTEXT,
                    owner_id=ActorStateOwnerId(str(context_id)),
                    validate_history=False,
                    existing_only=True,
                )
                try:
                    state = assemble_context_state(await log.read_complete_state())
                    require_context_store_owner(state, entry)
                    current = await artifacts.publication_loader.load_current(state)
                    artifacts.publication_installer.install_current(
                        definitions=current.definitions,
                        presentations=current.presentations,
                    )
                    await log.validate_typed_history()
                    receipt, _batch = await _process_domain_command(
                        command=command,
                        state=state,
                        state_type=ContextState,
                        installed_position=state.log_position,
                        actor_scope=ActorScope.CONTEXT,
                        message_scope=MessageScope.CONTEXT,
                        commands=artifacts.commands,
                        message_definitions=artifacts.message_definitions,
                        publication_loader=artifacts.publication_loader,
                        publication_installer=artifacts.publication_installer,
                        message_log=log,
                        state_commit_planner=partial(
                            plan_context_state_commit, owner_id=log.owner_id
                        ),
                        reduced_message_projector=finish_context_message,
                        install_state=lambda state: None,
                    )
                finally:
                    await log.close()
                await SQLiteMessageLog.await_pending_closes(
                    context_store_path(self._instance_root, context_id)
                )
                return receipt

    def resident_state(self, context_id: ContextId) -> ContextState:
        self._group()
        self._entry(context_id)
        if context_id in self._unavailable:
            raise self._unavailable_error(context_id) from self._unavailable[context_id]
        actor = self._actors.get(context_id)
        if actor is None or context_id in self._quiescing:
            raise ContextRuntimeUnavailableError(context_id)
        return actor.state

    def artifacts_for(self, context_id: ContextId) -> ContextActorArtifacts:
        self.resident_state(context_id)
        return self._owner_artifacts[context_id]

    async def request_close_reconciliation(self, context_id: ContextId) -> None:
        state = await self.snapshot(context_id)
        self._activity.publish_for_context(context_id, state.log_position).unwrap()

    def publish_live_hint(self, context_id: ContextId) -> None:
        """Tell readers a resident Context's live facts moved without a commit.

        Its reads change while its log does not, as when the model request of
        its live Step waits to be retried.
        """

        actor = self._actors.get(context_id)
        if actor is None:
            return
        published = self._activity.publish_for_context(
            context_id, actor.state.log_position
        )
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
        self.resident_state(context_id)
        return self._hubs[context_id].subscribe()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        actor = await self._owner(self._entry(context_id))
        return await actor.ref.ask(command, deadline=deadline)

    async def message(self, context_id: ContextId, message_id: MessageId) -> Message:
        await self._owner(self._entry(context_id))
        positioned = await self._logs[context_id].get(message_id)
        if positioned is None:
            raise LookupError(f"Context Message does not exist: {message_id}")
        return positioned[2]

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_command_receipt(command_id)

    async def read_history(
        self, context_id: ContextId, *, after: LogPosition, limit: int
    ) -> MessageHistoryPage:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_history(after=after, limit=limit)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].get(message_id)

    async def get_messages(
        self, context_id: ContextId, message_ids: tuple[MessageId, ...]
    ) -> Mapping[MessageId, PositionedMessage]:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].get_many(message_ids)

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_after(position, limit=limit)

    async def first_work_terminal_after(
        self,
        context_id: ContextId,
        work_item_id: WorkItemId,
        *,
        after: LogPosition,
        through: LogPosition,
    ) -> WorkTerminal | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].first_work_terminal_after(
            work_item_id, after=after, through=through
        )

    async def read_work_terminal(
        self,
        context_id: ContextId,
        work_item_id: WorkItemId,
        terminal_message_id: MessageId,
        *,
        through: LogPosition,
    ) -> WorkTerminal | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_work_terminal(
            work_item_id, terminal_message_id, through=through
        )

    async def latest_work_terminal(
        self, context_id: ContextId, work_item_id: WorkItemId, *, through: LogPosition
    ) -> WorkTerminal | None:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].latest_work_terminal(
            work_item_id, through=through
        )

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_by_name(name, after=after, limit=limit)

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
        await self._owner(self._entry(context_id))
        return await self._logs[context_id].read_named_before_time(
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
        actor = await self._owner(committed)
        metadata = actor.state.record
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
        await actor.ref.ask(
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
        opened = actor.state.record.opened_message_id
        if opened is None:
            raise ValueError("Context opening committed no acknowledgement")
        return opened

    async def _serve_owner(
        self, entry: ContextDirectoryEntry, *, task_status: TaskStatus[ContextActor]
    ) -> None:
        context_id = entry.intent.context_id
        initial = ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=entry.intent.parent_context_id,
                layer=entry.intent.layer,
                title=entry.intent.title,
                title_source=entry.intent.title_source,
                instructions=entry.intent.instructions,
                creation_requires_activation=entry.intent.creation_preparation
                is not None,
                provisioning_message_id=entry.provisioning_message_id,
                declarations=entry.intent.initial_declarations,
            ),
            workspace_grants=entry.intent.initial_workspace_grants,
            resources=ResourceState(
                scope=ResourceScope.CONTEXT, records=entry.intent.initial_resources
            ),
            definition_pins=retain_definition_pins(
                (), entry.intent.initial_declarations.plugin_bindings
            ),
        )
        artifacts = await self._artifacts.build()
        path = context_store_path(self._instance_root, context_id)
        owner_id = ActorStateOwnerId(str(context_id))
        self._opening_steps[context_id] = _OpeningStep.STORE
        if entry.phase is ContextProvisioningPhase.INTENT:
            try:
                log = await SQLiteMessageLog.create_exclusive(
                    path,
                    definitions=artifacts.message_definitions,
                    scope=MessageScope.CONTEXT,
                    owner_id=owner_id,
                    initial_plan=plan_initial_context_state(initial),
                )
                materialization = None
            except MessageLogStoreAlreadyExists:
                log, materialization = await SQLiteMessageLog.open_with_state(
                    path,
                    definitions=artifacts.message_definitions,
                    scope=MessageScope.CONTEXT,
                    owner_id=owner_id,
                    validate_history=False,
                )
        else:
            log, materialization = await SQLiteMessageLog.open_with_state(
                path,
                definitions=artifacts.message_definitions,
                scope=MessageScope.CONTEXT,
                owner_id=owner_id,
                validate_history=False,
            )
        stop = anyio.Event()
        closure = _OwnerClosure(completed=anyio.Event())
        self._closures[context_id] = closure
        hub = LogAdvanceHub(location=f"Context:{context_id}")
        started = False
        log_closed = False

        def quarantine(error: BaseException) -> None:
            stop.set()
            self._quarantine(context_id, error, _OwnerFailurePhase.COMMAND)

        try:
            self._opening_steps[context_id] = _OpeningStep.RECORDS
            if materialization is None:
                materialization = await log.read_current_state()
            async with self._state_load_slots:
                recovered = await to_thread.run_sync(
                    assemble_current_context_state, materialization
                )
            del materialization
            require_context_store_owner(recovered, entry)
            resource_store = ContentAddressedResourceStore(
                context_resources_root(self._instance_root, context_id)
            )

            async def read_message(
                message_id: MessageId,
            ) -> dict[int, PostedCommunicationMessage]:
                return await to_thread.run_sync(
                    partial(
                        read_held_message,
                        path,
                        owner_id=str(context_id),
                        message_id=message_id,
                    )
                )

            async def read_configuration(digest: str) -> ResolvedContext:
                return await to_thread.run_sync(
                    read_stored_run_configuration, path, digest
                )

            reconciled = False
            # The Instance names an external creation's input in this
            # Context's store before any fact of the Context indexes it.
            preparation = entry.intent.creation_preparation
            instance_named: frozenset[ResourceDigest] = (
                frozenset()
                if preparation is None or preparation.input.digest is None
                else frozenset({ResourceDigest(preparation.input.digest)})
            )

            async def history_loaded(state: ContextState) -> None:
                nonlocal reconciled
                # Interrupted preparation is discarded before this open's
                # first write. A later reload while the owner runs keeps the
                # bytes a running writer put before its fact commits.
                if not reconciled:
                    await to_thread.run_sync(
                        partial(
                            resource_store.reconcile_unpublished,
                            state.resources.records,
                            indexed_digests=state.value_index.committed_digests()
                            | instance_named,
                        )
                    )
                    reconciled = True
                self._history_loads[context_id] = self.history_loads(context_id) + 1

            self._opening_steps[context_id] = _OpeningStep.PLUGINS
            current_artifacts = await artifacts.publication_loader.load_current(
                recovered
            )
            artifacts.publication_installer.install_current(
                definitions=current_artifacts.definitions,
                presentations=current_artifacts.presentations,
            )
            self._opening_steps[context_id] = _OpeningStep.RECORDS
            await log.validate_typed_history()
            self._opening_steps[context_id] = _OpeningStep.ACTOR
            actor = ContextActor(
                message_log=log,
                initial_state=recovered,
                commands=artifacts.commands,
                message_definitions=artifacts.message_definitions,
                publication_loader=artifacts.publication_loader,
                publication_installer=artifacts.publication_installer,
                observer=CombinedLogAdvanceObserver(
                    hub, self._activity.scoped(context_id)
                ),
                on_fault=quarantine,
                mailbox_capacity=self._mailbox_capacity,
                shutdown_timeout_seconds=self._shutdown_timeout_seconds,
                stop_clock=self._stop_clock,
                history_loaded=history_loaded,
                history_load_slots=self._state_load_slots,
                read_run_configuration=read_configuration,
                read_message=read_message,
            )
            async with actor.running():
                await adopt_legacy_values(
                    actor,
                    context_store_path(self._instance_root, context_id).parent,
                    clock=self._clock,
                    command_timeout_seconds=self._command_timeout_seconds,
                )
                self._actors[context_id] = actor
                self._stored_grants.pop(context_id, None)
                self._owner_artifacts[context_id] = artifacts
                self._logs[context_id] = log
                self._hubs[context_id] = hub
                self._stops[context_id] = stop
                self._opening_steps.pop(context_id, None)
                started = True
                task_status.started(actor)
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
                for resource, close in (
                    ("message_log", log.close),
                    ("log_advance_hub", hub.aclose),
                ):
                    if resource == "message_log" and log_closed:
                        continue
                    try:
                        with anyio.fail_after(self._shutdown_limit()):
                            await close()
                    except (Exception, anyio.get_cancelled_exc_class()) as error:
                        closure.failure = error
                        self._quarantine(context_id, error, _OwnerFailurePhase.CLEANUP)
                        logger.error(
                            "Context owner cleanup failed: context_id={} resource={} error={}",
                            context_id,
                            resource,
                            error,
                        )
                closure.completed.set()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextSupervisor]:
        if self._opened_once:
            raise RuntimeError("ContextSupervisor has already owned its lifetime")
        self._opened_once = True
        async with anyio.create_task_group() as group:
            self._task_group = group
            try:
                yield self
            finally:
                for stop in self._stops.values():
                    stop.set()
                self._task_group = None
