"""Native Context residency opens durable owners without coupling sibling faults."""

import threading
from dataclasses import replace
from functools import partial
from pathlib import Path

import anyio
import pytest
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from helpers.context_owner import bare_context_artifacts
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.dashboard_projection_families import families_for_message_names
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime import context_supervisor
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.communication.channel_rows import is_member
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.commands import OPEN_CONTEXT
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
)
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.messaging.message_log import MessageLogError
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    RuntimeComponentId,
)


@pytest.mark.anyio
async def test_native_owner_provisioning_and_restart_use_the_same_opened_fact(
    tmp_path: Path,
):
    owner = ContextId("opaque/../personal")
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Personal",
            instructions="Work",
        ),
        MessageId("provisioned"),
    )

    def supervisor():
        return ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            activity=LogAdvanceHub(location="Context integration activity"),
            instance_root=tmp_path,
            directory=lambda: directory,
            artifacts=bare_context_artifacts(tmp_path),
            clock=lambda: OccurredAt(1),
            mailbox_capacity=4,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        )

    async with supervisor().running() as first:
        opened = await first.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, owner, MessageId("provisioned"), opened
        )
        state = await first.now(owner)
        assert state.record.opened_message_id == opened
        assert await first.read(owner, lambda rows: rows.all(WORK_ITEM)) == ()
        opening = await first.read_command_receipt(
            owner, derive_downstream_command_id(MessageId("provisioned"), OPEN_CONTEXT)
        )
        assert opening is not None
        opening_facts = await first.read_after(owner, LogPosition(0), limit=100)
        assert (
            tuple(message.meta.id for _, _, message in opening_facts)
            == opening.receipt.message_ids
        )
        assert tuple(
            message.meta.id
            for _, _, message in opening_facts
            if message.meta.name == CONTEXT_OPENED
        ) == (opened,)
        assert state.position == opening.receipt.last_position
        for endpoint in (context_endpoint_id(owner), dashboard_endpoint_id(owner)):
            assert await first.read(
                owner,
                partial(
                    is_member,
                    channel_id=operator_channel_id(owner),
                    endpoint_id=endpoint,
                ),
            )
        assert await first.ensure_context(directory.entries[0]) == opened
        assert await first.now(owner) == state
        subscription = first.subscribe(owner)
        configuration = ContextPluginConfiguration(
            name=PluginName("mail"),
            config=ValidatedPluginConfig(
                content_digest=PluginContentDigest("a" * 64), values={"region": "eu"}
            ),
            configuration_message_id=MessageId("configured"),
        )
        command = Command(
            command_id=CommandId("configure"),
            name=CommandName("context.configure_plugin"),
            data=ConfigureContextPlugin(
                context_id=owner,
                expected_revision=0,
                configuration=configuration,
                message_id=configuration.configuration_message_id,
                occurred_at=OccurredAt(2),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("operator"),
                ),
            ),
        )
        receipt = await first.submit(owner, command, deadline=create_local_deadline(5))
        assert (
            await first.submit(owner, command, deadline=create_local_deadline(5))
            == receipt
        )
        assert await subscription.receive() == receipt.last_position
        committed = await first.now(owner)
        assert committed.position == receipt.last_position
        assert await first.read_after(
            owner, opening.receipt.last_position, limit=100
        ) == (await first.get_message(owner, configuration.configuration_message_id),)
        await subscription.aclose()
    async with supervisor().running() as restarted:
        assert await restarted.ensure_context(directory.entries[0]) == opened
        recovered = await restarted.now(owner)
        assert recovered == committed
        assert recovered.record.declarations.plugin_configurations == (configuration,)
        message = await restarted.message(owner, opened)
        assert message.meta.id == opened


@pytest.mark.anyio
async def test_missing_ready_store_is_unavailable_without_fabricating_a_new_store(
    tmp_path: Path,
):
    owner = ContextId("missing")
    entry = ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Missing",
            instructions="",
        ),
        provisioning_message_id=MessageId("provisioned"),
    )
    directory = acknowledge_context_ready(
        ContextDirectory(personal_context_id=owner, entries=(entry,)),
        owner,
        entry.provisioning_message_id,
        MessageId("opened"),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Context integration activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with supervisor.running():
        with pytest.raises(ContextRuntimeUnavailableError) as raised:
            await supervisor.now(owner)
        assert isinstance(raised.value.__cause__, MessageLogError)
    assert tuple(tmp_path.iterdir()) == ()


@pytest.mark.anyio
async def test_uncommitted_intent_and_expired_supervisor_cannot_open_or_read(
    tmp_path: Path,
):
    owner = ContextId("uncommitted")
    directory = ContextDirectory()
    entry = ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Uncommitted",
            instructions="",
        ),
        provisioning_message_id=MessageId("invented"),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Context integration activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with supervisor.running():
        with pytest.raises(ContextNotFoundError):
            await supervisor.ensure_context(entry)
    with pytest.raises(ActorClosedError):
        await supervisor.ensure_context(entry)
    assert tuple(tmp_path.iterdir()) == ()


@pytest.mark.anyio
async def test_a_committed_command_tells_a_change_reader_which_messages_it_appended(
    tmp_path: Path,
):
    owner = ContextId("opaque/../personal")
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Personal",
            instructions="Work",
        ),
        MessageId("provisioned"),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Context integration activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with supervisor.running() as running:
        changes = running.subscribe_changes()
        opened = await running.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, owner, MessageId("provisioned"), opened
        )
        configuration = ContextPluginConfiguration(
            name=PluginName("mail"),
            config=ValidatedPluginConfig(
                content_digest=PluginContentDigest("a" * 64), values={"region": "eu"}
            ),
            configuration_message_id=MessageId("configured"),
        )
        await running.submit(
            owner,
            Command(
                command_id=CommandId("configure"),
                name=CommandName("context.configure_plugin"),
                data=ConfigureContextPlugin(
                    context_id=owner,
                    expected_revision=0,
                    configuration=configuration,
                    message_id=configuration.configuration_message_id,
                    occurred_at=OccurredAt(2),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("operator"),
                    ),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        names: frozenset[str] = frozenset()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while "context.plugin_configured" not in names:
                observed = await changes.receive()
                names = observed.message_names.get(owner, frozenset())
        assert families_for_message_names(names) != families_for_message_names([])
        await changes.aclose()


@pytest.mark.anyio
async def test_an_owner_that_opens_while_the_lifetime_ends_ends_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost Instance root stops the owners while requests are still served."""

    owner = ContextId("personal")
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Personal",
            instructions="Work",
        ),
        MessageId("provisioned"),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Context integration activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    opens, stopped = anyio.Event(), anyio.Event()
    validate = SQLiteMessageLog.validate_typed_history

    async def held(log: SQLiteMessageLog) -> None:
        opens.set()
        await stopped.wait()
        await validate(log)

    monkeypatch.setattr(SQLiteMessageLog, "validate_typed_history", held)

    async def request() -> None:
        with pytest.raises(ActorClosedError):
            await supervisor.ensure_context(directory.entries[0])

    async def serve() -> None:
        async with supervisor.running():
            requests.start_soon(request)
            await opens.wait()

    async with anyio.create_task_group() as requests:
        requests.start_soon(serve)
        await opens.wait()
        await anyio.wait_all_tasks_blocked()
        stopped.set()


@pytest.mark.anyio
async def test_a_new_context_opens_though_its_owner_is_released_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the store of a new Context and its opening nobody asks its owner."""

    owner = ContextId("personal")
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create"),
            title="Personal",
            instructions="Work",
        ),
        MessageId("provisioned"),
    )
    asked_on: list[threading.Thread] = []

    def no_request(_context_id: ContextId) -> None:
        asked_on.append(threading.current_thread())

    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Context integration activity"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=replace(bare_context_artifacts(tmp_path), open_request=no_request),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )

    def read_and_released(path, context_id, question, **options):
        answer = read_context_rows(path, context_id, question, **options)
        assert anyio.from_thread.run(supervisor.release, context_id)
        return answer

    monkeypatch.setattr(context_supervisor, "read_context_rows", read_and_released)
    async with supervisor.running():
        opened = await supervisor.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, owner, MessageId("provisioned"), opened
        )
        assert (await supervisor.now(owner)).record.opened_message_id == opened
    # The event loop writes what this reads, so no other thread may ask it.
    assert set(asked_on) == {threading.current_thread()}
