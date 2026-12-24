"""Native Context residency opens durable owners without coupling sibling faults."""

from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_builtin_upgrade import UPGRADE_CONTEXT_BUILTIN_PLUGINS
from perdura.app.dashboard_projection_families import families_for_message_names
from perdura.infra.runtime import context_supervisor
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.ref import ActorClosedError
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import (
    OPEN_CONTEXT,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
)
from perdura.kernel.context.plugin_commands import (
    ConfigureContextPlugin,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.security_commands import ChangeContextResourceGrants
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.command import (
    Command,
    CommandDefinitionRegistry,
)
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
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
    PluginVersion,
    RuntimeComponentId,
)
from pydantic import BaseModel


class Publications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        raise ValueError("No package publications in this traversal")

    async def load_current(self, state: BaseModel) -> CurrentMessageDefinitionArtifacts:
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())


class Artifacts:
    async def build(self) -> ContextActorArtifacts:
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        definitions, installer = compose_effective_message_definition_registry(registry)
        commands = CommandDefinitionRegistry()
        for definition in context_command_definitions(
            ExecutionConfig(runtime_operation_timeout_seconds=5),
            message_definitions=definitions,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            commands=commands,
            message_definitions=definitions,
            publication_loader=Publications(),
            publication_installer=installer,
        )


@pytest.mark.anyio
async def test_native_owner_provisioning_and_restart_use_the_same_opened_fact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
            artifacts=Artifacts(),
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
        state = await first.snapshot(owner)
        assert state.record.opened_message_id == opened
        assert state.work.items == ()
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
        assert state.log_position == opening.receipt.last_position
        assert state.communication.is_member(
            operator_channel_id(owner), context_endpoint_id(owner)
        )
        assert state.communication.is_member(
            operator_channel_id(owner), dashboard_endpoint_id(owner)
        )
        assert await first.ensure_context(directory.entries[0]) == opened
        assert await first.snapshot(owner) == state
        assert first.resident_state(owner) == state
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
        committed = await first.snapshot(owner)
        assert committed.log_position == receipt.last_position
        assert await first.read_after(
            owner, opening.receipt.last_position, limit=100
        ) == (await first.get_message(owner, configuration.configuration_message_id),)
        await subscription.aclose()
    entered = anyio.Event()
    release = Event()
    assemble = context_supervisor.assemble_current_context_state

    def held_assembly(materialization):
        anyio.from_thread.run_sync(entered.set)
        if not release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("Current state assembly was not released")
        return assemble(materialization)

    monkeypatch.setattr(
        context_supervisor, "assemble_current_context_state", held_assembly
    )
    async with supervisor().running() as restarted:

        async def open_owner() -> None:
            assert await restarted.ensure_context(directory.entries[0]) == opened

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(open_owner)
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                with pytest.raises(ContextRuntimeUnavailableError):
                    restarted.resident_state(owner)
            finally:
                release.set()
        recovered = await restarted.snapshot(owner)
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
        artifacts=Artifacts(),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with supervisor.running():
        with pytest.raises(MessageLogError):
            await supervisor.read_secret_bindings(owner)
        with pytest.raises(ContextRuntimeUnavailableError):
            await supervisor.snapshot(owner)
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
        artifacts=Artifacts(),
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
        artifacts=Artifacts(),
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
async def test_a_closed_owner_s_stated_facts_are_read_once_until_it_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    owner = ContextId("a_shared")
    shared = ContextResourceGrant(
        resource=SharedContextResource.MEMORY,
        audience=ResourceAudience.ALL_CONTEXTS,
        grantee_context_id=None,
        export_id=None,
        access=FileAccess.READ_ONLY,
    )
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(resource_grants=(shared,)),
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
            artifacts=Artifacts(),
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

    reads: list[Path] = []
    read = context_supervisor.read_current_state_partitions

    def counted(path: Path, **options):
        reads.append(path)
        return read(path, **options)

    monkeypatch.setattr(context_supervisor, "read_current_state_partitions", counted)
    async with supervisor().running() as restarted:
        assert await restarted.read_resource_grants(owner) == (shared,)
        assert await restarted.read_resource_grants(owner) == (shared,)
        assert len(reads) == 1
        before = await restarted.read_routing_metadata(owner)
        assert await restarted.read_routing_metadata(owner) == before
        assert len(reads) == 2
        with pytest.raises(ContextRuntimeUnavailableError):
            restarted.resident_state(owner)
        record = (await restarted.current(owner)).record
        await restarted.submit(
            owner,
            Command(
                command_id=CommandId("stop-sharing"),
                name=CommandName("context.change_resource_grants"),
                data=ChangeContextResourceGrants(
                    context_id=owner,
                    expected_revision=record.revision,
                    resource_grants=(),
                    message_id=MessageId("stopped-sharing"),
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
        assert await restarted.read_resource_grants(owner) == ()
        committed = await restarted.read_routing_metadata(owner)
        assert committed.revision == before.revision + 1
    async with supervisor().running() as again:
        assert await again.read_resource_grants(owner) == ()
        assert (await again.read_routing_metadata(owner)).revision == committed.revision


async def test_a_metadata_read_begun_before_a_re_pin_is_not_kept_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    owner = ContextId("a_repinned")
    binding = PluginBinding(
        name=PluginName("retired"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("provisioned"),
    )
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(plugin_bindings=(binding,)),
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
            artifacts=Artifacts(),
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
        created = await first.current(owner)

    entered = anyio.Event()
    release = Event()
    read = context_supervisor.read_current_state_partitions

    def held(path: Path, **options):
        materialization = read(path, **options)
        anyio.from_thread.run_sync(entered.set)
        if not release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("The metadata read was not released")
        return materialization

    monkeypatch.setattr(context_supervisor, "read_current_state_partitions", held)
    revisions: list[int] = []
    order: list[str] = []
    async with supervisor().running() as restarted:

        async def read_metadata() -> None:
            revisions.append((await restarted.read_routing_metadata(owner)).revision)
            order.append("read")

        async def re_pin() -> None:
            await restarted.repin_builtins(
                owner,
                Command(
                    command_id=CommandId("re-pin"),
                    name=UPGRADE_CONTEXT_BUILTIN_PLUGINS,
                    data=UpgradeContextBuiltinPlugins(
                        context_id=owner,
                        expected_revision=created.record.revision,
                        expected_log_position=int(created.log_position),
                        releases=(binding,),
                        message_id=MessageId("re-pinned"),
                        occurred_at=OccurredAt(2),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("operator"),
                        ),
                    ),
                ),
            )
            order.append("re-pin")

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(read_metadata)
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                tasks.start_soon(re_pin)
                await anyio.wait_all_tasks_blocked()
            finally:
                release.set()
        assert order == ["read", "re-pin"]
        with pytest.raises(ContextRuntimeUnavailableError):
            restarted.resident_state(owner)
        await read_metadata()
        assert revisions[1] == revisions[0] + 1
