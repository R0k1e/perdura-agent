from __future__ import annotations

import os
import signal
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from enum import StrEnum, unique
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import perdura.infra.persistence.instance.store_readiness as store_readiness_module
import perdura.infra.runtime.instance_lifecycle as instance_lifecycle_module
import pytest
from anyio import Event, create_task_group, open_signal_receiver, to_thread
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
    InstanceStoreInspection,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.actor_state_recovery import (
    ActorStateRecovery,
    recover_instance_state,
)
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
    InstanceRuntimeCapabilities,
    new_change_setup_phase_command,
)
from perdura.infra.runtime.instance_lifecycle import (
    open_instance_lifecycle as _open_instance_lifecycle,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    InstanceLockUnavailable,
    instance_lock_path,
)
from perdura.infra.setup.service import SetupService
from perdura.kernel.actor.domain_command import (
    LogAdvanceObserver,
    ObserverPublishFailure,
)
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.ref import ActorClosedError, ActorMailbox
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.settings_models import HostEnvironmentDefaults
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    ActorStateOwnerId,
)
from perdura.kernel.messaging.command import (
    CommandDefinitionRegistry,
    CommandFingerprint,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    ValidatedMessageDefinitionPublication,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
    MessageDefinitionPublicationLoader,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    MessageLog,
)
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.kernel.resource.definitions import ResourceIntegrityValidator
from perdura.primitive.identities import CommandId, CommandName, LogPosition
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel
from returns.result import Result, Success

open_instance_lifecycle = partial(
    _open_instance_lifecycle,
    runtime_operation_timeout_seconds=30.0,
)


@unique
class _StartupStage(StrEnum):
    LOCK = "lock"
    GATE = "gate"
    DEFINITIONS = "definitions"
    COMMANDS = "commands"
    LOG = "log"
    CURRENT_STATE = "current_state"
    ACTOR = "actor"
    CAPABILITIES = "capabilities"
    LOADER = "loader"
    OBSERVER = "observer"
    EXTERNAL_INGRESS_CLOSED = "external_ingress_closed"
    ACTOR_INGRESS_CLOSED = "actor_ingress_closed"
    IN_FLIGHT_DURABLE = "in_flight_durable"
    RESOURCES_CLOSED = "resources_closed"
    SQLITE_CLOSED = "sqlite_closed"
    INSTANCE_LOCK_RELEASED = "instance_lock_released"


class _TrackingCapabilityFactory:
    def __init__(self, stages: list[_StartupStage]) -> None:
        self._stages = stages

    @asynccontextmanager
    async def __call__(
        self,
        runtime: InstanceLifecycle,
    ) -> AsyncIterator[InstanceRuntimeCapabilities]:
        del runtime
        self._stages.append(_StartupStage.CAPABILITIES)
        try:
            yield InstanceRuntimeCapabilities(
                setup=MagicMock(spec=SetupService),
                settings=MagicMock(spec=SettingsUseCases),
                plugins=MagicMock(spec=PluginUseCases),
                plugin_runtime_lifecycle=MagicMock(spec=PluginRuntimeLifecycle),
            )
        finally:
            self._stages.append(_StartupStage.RESOURCES_CLOSED)


class _TrackingLoader:
    def __init__(self, stages: list[_StartupStage]) -> None:
        self._stages = stages

    async def load_current(
        self,
        state: BaseModel,
    ) -> CurrentMessageDefinitionArtifacts:
        del state
        self._stages.append(_StartupStage.LOADER)
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())

    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        del state
        self._stages.append(_StartupStage.LOADER)
        raise AssertionError(
            "test_instance_runtime_startup_order:_TrackingLoader.load: "
            f"unexpected publication message_id={message.meta.id!r}"
        )


class _TrackingObserver:
    def __init__(self, stages: list[_StartupStage]) -> None:
        self._stages = stages

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        self._stages.append(_StartupStage.OBSERVER)
        return Success(None)


def _holder(runtime_id: str) -> InstanceLockHolder:
    return InstanceLockHolder(
        pid=os.getpid(),
        started_at=1.0,
        runtime_id=runtime_id,
    )


def _metadata_identity(path: Path) -> tuple[int, int, int, int, int]:
    metadata = path.stat(follow_symlinks=False)
    return (
        metadata.st_mode,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _assert_contending_lock_is_rejected(
    instance_root: Path,
    holder: InstanceLockHolder,
) -> None:
    contender = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=holder,
    )
    try:
        contender.acquire()
    except InstanceLockUnavailable:
        return
    contender.release()
    raise AssertionError(
        "test_instance_runtime_startup_order: generation gate ran before the "
        f"instance lock was held; instance_root={str(instance_root)!r}"
    )


def _install_order_tracking(
    *,
    monkeypatch: pytest.MonkeyPatch,
    instance_root: Path,
    stages: list[_StartupStage],
) -> None:
    real_acquire = InstanceLock.acquire
    real_gate = store_readiness_module.inspect_instance_store_generation
    real_definitions = build_instance_message_definitions
    real_commands = instance_lifecycle_module.build_instance_command_definitions
    real_log_open = SQLiteMessageLog.open
    real_recover = recover_instance_state
    real_actor_running = InstanceActor.running

    def _acquire(lock: InstanceLock) -> None:
        real_acquire(lock)
        stages.append(_StartupStage.LOCK)

    async def _gate(root: Path) -> InstanceStoreInspection:
        await to_thread.run_sync(
            _assert_contending_lock_is_rejected,
            root,
            _holder("contender"),
        )
        stages.append(_StartupStage.GATE)
        return await real_gate(root)

    def _definitions() -> MessageDefinitionRegistry:
        stages.append(_StartupStage.DEFINITIONS)
        return real_definitions()

    def _commands(
        *,
        message_definitions: EffectiveMessageDefinitionRegistry,
        resource_integrity_validator: ResourceIntegrityValidator,
    ) -> CommandDefinitionRegistry:
        stages.append(_StartupStage.COMMANDS)
        return real_commands(
            message_definitions=message_definitions,
            resource_integrity_validator=resource_integrity_validator,
        )

    async def _open_log(
        cls: type[SQLiteMessageLog],
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
    ) -> SQLiteMessageLog:
        del cls
        stages.append(_StartupStage.LOG)
        return await real_log_open(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
        )

    async def _recover(
        message_log: SQLiteMessageLog,
        *,
        host_defaults: HostEnvironmentDefaults,
    ) -> ActorStateRecovery[InstanceState]:
        stages.append(_StartupStage.CURRENT_STATE)
        return await real_recover(message_log, host_defaults=host_defaults)

    @asynccontextmanager
    async def _running(
        cls: type[InstanceActor],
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
        del cls
        stages.append(_StartupStage.ACTOR)
        async with real_actor_running(
            message_log=message_log,
            commands=commands,
            message_definitions=message_definitions,
            publication_loader=publication_loader,
            publication_installer=publication_installer,
            initial_state=initial_state,
            observer=observer,
            mailbox_capacity=mailbox_capacity,
            on_fault=on_fault,
        ) as actor:
            yield actor

    monkeypatch.setattr(InstanceLock, "acquire", _acquire)
    monkeypatch.setattr(
        store_readiness_module, "inspect_instance_store_generation", _gate
    )
    monkeypatch.setattr(
        instance_lifecycle_module, "build_instance_message_definitions", _definitions
    )
    monkeypatch.setattr(
        instance_lifecycle_module, "build_instance_command_definitions", _commands
    )
    monkeypatch.setattr(SQLiteMessageLog, "open", classmethod(_open_log))
    monkeypatch.setattr(instance_lifecycle_module, "recover_instance_state", _recover)
    monkeypatch.setattr(InstanceActor, "running", classmethod(_running))
    assert instance_root.parent.exists()


@pytest.mark.anyio
async def test_open_instance_lifecycle_has_one_fixed_startup_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    stages: list[_StartupStage] = []
    _install_order_tracking(
        monkeypatch=monkeypatch,
        instance_root=instance_root,
        stages=stages,
    )

    async with open_instance_lifecycle(
        instance_root=instance_root,
        holder=_holder("ordered-startup"),
        instance_publication_loader=_TrackingLoader(stages),
        observer=_TrackingObserver(stages),
        mailbox_capacity=2,
        capability_factory=_TrackingCapabilityFactory(stages),
    ):
        assert stages == [
            _StartupStage.LOCK,
            _StartupStage.GATE,
            _StartupStage.DEFINITIONS,
            _StartupStage.LOG,
            _StartupStage.CURRENT_STATE,
            _StartupStage.LOADER,
            _StartupStage.COMMANDS,
            _StartupStage.ACTOR,
            _StartupStage.CAPABILITIES,
        ]


@pytest.mark.anyio
async def test_rejected_layout_stops_after_gate_without_touching_instance_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    marker = instance_root / "setup_state.json"
    marker.write_bytes(b"legacy setup authority")
    root_before = _metadata_identity(instance_root)
    marker_before = _metadata_identity(marker)
    entries_before = tuple(sorted(path.name for path in instance_root.iterdir()))
    stages: list[_StartupStage] = []
    _install_order_tracking(
        monkeypatch=monkeypatch,
        instance_root=instance_root,
        stages=stages,
    )

    with pytest.raises(InstanceStoreGenerationRejected):
        async with open_instance_lifecycle(
            instance_root=instance_root,
            holder=_holder("rejected-startup"),
            instance_publication_loader=_TrackingLoader(stages),
            observer=_TrackingObserver(stages),
            mailbox_capacity=2,
            capability_factory=_TrackingCapabilityFactory(stages),
        ):
            raise AssertionError("rejected instance runtime unexpectedly opened")

    root_after = _metadata_identity(instance_root)
    marker_after = _metadata_identity(marker)
    assert stages == [_StartupStage.LOCK, _StartupStage.GATE]
    assert (
        tuple(sorted(path.name for path in instance_root.iterdir())) == entries_before
    )
    assert marker.read_bytes() == b"legacy setup authority"
    assert root_after == root_before
    assert marker_after == marker_before


@pytest.mark.anyio
async def test_sigterm_closes_ingress_and_durably_finishes_in_flight_before_lock_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    stages: list[_StartupStage] = []
    runtime_ready = Event()
    append_entered = Event()
    permit_append = Event()
    actor_ingress_closed = Event()
    shutdown_complete = Event()
    opened: list[InstanceLifecycle] = []
    receipts: list[AppendReceipt] = []
    actor_ingress_recorded = False
    real_commit_batch = SQLiteMessageLog.commit_batch
    real_close_log = SQLiteMessageLog.close
    real_close_ingress = ActorMailbox.close_ingress
    real_release_lock = InstanceLock.release

    async def _blocked_commit_batch(
        message_log: SQLiteMessageLog,
        *,
        command_id: CommandId,
        command_name: CommandName,
        command_fingerprint: CommandFingerprint,
        messages: tuple[Message, ...],
        state_plan: ActorStateCommitPlan,
        tombstones: tuple[MessageTombstone, ...] = (),
    ) -> AppendReceipt:
        append_entered.set()
        await permit_append.wait()
        receipt = await real_commit_batch(
            message_log,
            command_id=command_id,
            command_name=command_name,
            command_fingerprint=command_fingerprint,
            messages=messages,
            state_plan=state_plan,
            tombstones=tombstones,
        )
        stages.append(_StartupStage.IN_FLIGHT_DURABLE)
        return receipt

    async def _close_ingress(mailbox: ActorMailbox[object, object]) -> None:
        nonlocal actor_ingress_recorded
        await real_close_ingress(mailbox)
        if not actor_ingress_recorded:
            actor_ingress_recorded = True
            stages.append(_StartupStage.ACTOR_INGRESS_CLOSED)
            actor_ingress_closed.set()

    async def _close_log(message_log: SQLiteMessageLog) -> None:
        await real_close_log(message_log)
        stages.append(_StartupStage.SQLITE_CLOSED)

    def _release_lock(lock: InstanceLock) -> None:
        real_release_lock(lock)
        stages.append(_StartupStage.INSTANCE_LOCK_RELEASED)

    monkeypatch.setattr(SQLiteMessageLog, "commit_batch", _blocked_commit_batch)
    monkeypatch.setattr(SQLiteMessageLog, "close", _close_log)
    monkeypatch.setattr(ActorMailbox, "close_ingress", _close_ingress)
    monkeypatch.setattr(InstanceLock, "release", _release_lock)

    async def _run_until_sigterm() -> None:
        with open_signal_receiver(signal.SIGTERM) as signals:
            async with open_instance_lifecycle(
                instance_root=instance_root,
                holder=_holder("sigterm-order"),
                instance_publication_loader=_TrackingLoader(stages),
                observer=_TrackingObserver(stages),
                mailbox_capacity=2,
                capability_factory=_TrackingCapabilityFactory(stages),
            ) as instance:
                opened.append(instance.lifecycle)
                runtime_ready.set()
                await anext(signals)
                stages.append(_StartupStage.EXTERNAL_INGRESS_CLOSED)
        shutdown_complete.set()

    async def _submit_in_flight() -> None:
        receipt = await opened[0].submit_instance(
            new_change_setup_phase_command(SetupPhase.INCOMPLETE)
        )
        receipts.append(receipt)

    async with create_task_group() as task_group:
        task_group.start_soon(_run_until_sigterm)
        await runtime_ready.wait()
        task_group.start_soon(_submit_in_flight)
        await append_entered.wait()
        os.kill(os.getpid(), signal.SIGTERM)
        await actor_ingress_closed.wait()
        with pytest.raises(ActorClosedError):
            await opened[0].submit_instance(
                new_change_setup_phase_command(SetupPhase.COMPLETE)
            )
        assert _StartupStage.SQLITE_CLOSED not in stages
        assert _StartupStage.INSTANCE_LOCK_RELEASED not in stages
        permit_append.set()
        await shutdown_complete.wait()

    assert len(receipts) == 1
    shutdown_stages = [
        stage
        for stage in stages
        if stage
        in {
            _StartupStage.EXTERNAL_INGRESS_CLOSED,
            _StartupStage.RESOURCES_CLOSED,
            _StartupStage.ACTOR_INGRESS_CLOSED,
            _StartupStage.IN_FLIGHT_DURABLE,
            _StartupStage.SQLITE_CLOSED,
            _StartupStage.INSTANCE_LOCK_RELEASED,
        }
    ]
    assert shutdown_stages == [
        _StartupStage.EXTERNAL_INGRESS_CLOSED,
        _StartupStage.ACTOR_INGRESS_CLOSED,
        _StartupStage.IN_FLIGHT_DURABLE,
        _StartupStage.RESOURCES_CLOSED,
        _StartupStage.SQLITE_CLOSED,
        _StartupStage.INSTANCE_LOCK_RELEASED,
    ]


pytestmark = pytest.mark.contract_family("runtime.host")
