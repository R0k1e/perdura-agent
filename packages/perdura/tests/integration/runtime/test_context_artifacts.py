"""Native composition admits real CAS resources through the Context writer."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event

import pytest
from helpers.context_definitions import fixture_delivery_policy
from helpers.context_execution import read_responsible, responsible_descriptor
from helpers.instance_state import build_empty_instance_state
from helpers.plugin_message_package import (
    stored_message_declarations,
    weather_message_package,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.infra.plugin.message_definition_package import ResourcePluginPackageReader
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_artifacts import NativeContextArtifactsFactory
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.definitions import ResourceCommandDependencies
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
    RuntimeComponentId,
)
from pydantic import BaseModel

pytestmark = pytest.mark.contract_family("runtime.files")


def test_resource_publication_reports_directory_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = b"a complete immutable resource"
    digest = sha256(content).hexdigest()
    root = tmp_path / "content"
    parent = root / "sha256" / digest[:2]
    parent.mkdir(parents=True)
    original_fsync = os.fsync

    def fail_directory_sync(descriptor: int) -> None:
        if (parent / digest).exists() and stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory synchronization failed")
        original_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)

    with pytest.raises(OSError, match="directory synchronization failed"):
        ContentAddressedResourceStore(root).put(content)

    assert (parent / digest).read_bytes() == content
    assert [path.name for path in parent.iterdir()] == [digest]


def test_concurrent_resource_writers_cannot_acknowledge_an_unsynchronized_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = b"one resource shared by two writers"
    digest = sha256(content).hexdigest()
    root = tmp_path / "content"
    target = root / "sha256" / digest[:2] / digest
    target.parent.mkdir(parents=True)
    published = Event()
    release_publisher = Event()
    original_link = os.link
    original_fsync = os.fsync

    def hold_published_link(source: Path, destination: Path) -> None:
        original_link(source, destination)
        published.set()
        if not release_publisher.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("test did not release the resource publisher")

    def fail_publication_sync(descriptor: int) -> None:
        if target.exists() and stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("publication directory synchronization failed")
        original_fsync(descriptor)

    monkeypatch.setattr(os, "link", hold_published_link)
    monkeypatch.setattr(os, "fsync", fail_publication_sync)
    store = ContentAddressedResourceStore(root)
    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(store.put, content)
        try:
            assert published.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            with pytest.raises(
                OSError, match="publication directory synchronization failed"
            ):
                store.put(content)
        finally:
            release_publisher.set()
        with pytest.raises(
            OSError, match="publication directory synchronization failed"
        ):
            writer.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert target.read_bytes() == content
    assert [path.name for path in target.parent.iterdir()] == [digest]


def _resources(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if isinstance(state, ContextState) and scope is ResourceScope.CONTEXT:
        return state.resources
    if isinstance(state, InstanceState) and scope is ResourceScope.INSTANCE:
        return state.resources
    raise ValueError("Resource scope does not match the selected owner")


@pytest.mark.anyio
async def test_real_resource_admission_and_restart_use_native_context_artifacts(
    tmp_path: Path,
) -> None:
    owner = ContextId("research")
    instance = build_empty_instance_state()
    content = ContentAddressedResourceStore(tmp_path / "content")
    catalog_content = ContentAddressedResourceStore(tmp_path / "catalog")
    artifacts = NativeContextArtifactsFactory(
        message_declarations=stored_message_declarations,
        skill_is_effective=lambda run, plugin, name: False,
        delivery_policies=fixture_delivery_policy,
        execution_config=StepExecutionConfig(runtime_operation_timeout_seconds=5),
        instance_state=lambda: instance,
        instance_package_reader=ResourcePluginPackageReader(
            state_selector=_resources,
            store=catalog_content,
            scope=ResourceScope.INSTANCE,
        ),
        builtin_package_identities=frozenset(),
        builtin_definitions=(),
        builtin_presentations=(),
        resource_dependencies=ResourceCommandDependencies(
            state_selector=_resources,
            integrity_validator=lambda record, _state: content.verify(record),
        ),
    )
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
            title="Research",
            instructions="Read",
        ),
        MessageId("intent"),
    )

    def supervisor() -> ContextSupervisor:
        return ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            activity=LogAdvanceHub(location="Context integration activity"),
            instance_root=tmp_path,
            directory=lambda: directory,
            artifacts=artifacts,
            clock=lambda: OccurredAt(1),
            mailbox_capacity=4,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        )

    stored = content.put(b"An immutable research result")
    record = ResourceRecord(
        resource_id=ResourceId("result"),
        digest=stored.digest,
        size=stored.size,
        media_type=MediaType("text/plain"),
        locator=stored.locator,
    )
    command = Command(
        command_id=CommandId("register"),
        name=register_resource_command_name(ResourceScope.CONTEXT),
        data=RegisterResource(
            record=record, message_id=MessageId("registered"), occurred_at=OccurredAt(2)
        ),
    )
    async with supervisor().running() as current:
        opened = await current.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, owner, MessageId("intent"), opened
        )
        receipt = await current.submit(
            owner, command, deadline=create_local_deadline(5)
        )
        assert (await current.snapshot(owner)).resources.require(
            record.resource_id
        ) == record
        duplicate = await current.submit(
            owner, command, deadline=create_local_deadline(5)
        )
        assert duplicate == receipt
    async with supervisor().running() as restarted:
        recovered = (await restarted.snapshot(owner)).resources.require(
            record.resource_id
        )
        assert recovered == record
        assert content.read(recovered) == b"An immutable research result"


@pytest.mark.anyio
async def test_first_child_run_installs_inherited_definitions_before_restart(
    tmp_path: Path,
) -> None:
    manifest_bytes, package = weather_message_package()
    catalog_store = ContentAddressedResourceStore(tmp_path / "catalog")
    stored = catalog_store.put(package)
    name, version = PluginName("weather"), PluginVersion("1.0.0")
    digest = PluginContentDigest(sha256(package).hexdigest())
    package_id = ResourceId("weather-package")
    instance = build_empty_instance_state().model_copy(
        update={
            "plugins": InstancePluginState(
                packages=(
                    PluginCatalogPackage(
                        name=name,
                        version=version,
                        content_digest=digest,
                        package_id=package_id,
                        manifest=PluginManifest.model_validate(
                            json.loads(manifest_bytes)
                        ),
                        admission_message_id=MessageId("catalog-admission"),
                        admitted_for=None,
                    ),
                )
            ),
            "resources": ResourceState(
                scope=ResourceScope.INSTANCE,
                records=(
                    ResourceRecord(
                        resource_id=package_id,
                        digest=stored.digest,
                        size=stored.size,
                        media_type=MediaType("application/zip"),
                        locator=stored.locator,
                    ),
                ),
            ),
        }
    )
    parent_id, child_id = ContextId("parent"), ContextId("child")
    parent_endpoint, child_endpoint = (
        responsible_descriptor(parent_id),
        responsible_descriptor(child_id),
    )
    directory = admit_context_intent(
        ContextDirectory(),
        ContextProvisioningIntent(
            context_id=parent_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create-parent"),
            title="Parent",
            instructions="",
            initial_responsible=parent_endpoint,
            parent_endpoint=None,
            initial_declarations=ContextDeclarations(
                plugin_bindings=(
                    PluginBinding(
                        name=name,
                        version=version,
                        content_digest=digest,
                        binding_message_id=MessageId("parent-intent"),
                    ),
                )
            ),
        ),
        MessageId("parent-intent"),
    )
    artifacts = NativeContextArtifactsFactory(
        message_declarations=stored_message_declarations,
        instance_state=lambda: instance,
        instance_package_reader=ResourcePluginPackageReader(
            state_selector=_resources, store=catalog_store, scope=ResourceScope.INSTANCE
        ),
        builtin_package_identities=frozenset(),
        builtin_definitions=(),
        builtin_presentations=(),
        execution_config=StepExecutionConfig(runtime_operation_timeout_seconds=5),
        skill_is_effective=lambda run, plugin, name: False,
        delivery_policies=fixture_delivery_policy,
        resource_dependencies=ResourceCommandDependencies(
            state_selector=_resources,
            integrity_validator=lambda record, state: ContentAddressedResourceStore(
                tmp_path / "context-content"
            ).verify(record),
        ),
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="inherited definitions"),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=artifacts,
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with supervisor.running():
        opened = await supervisor.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, parent_id, MessageId("parent-intent"), opened
        )
        child_intent = ContextProvisioningIntent(
            context_id=child_id,
            parent_context_id=parent_id,
            layer=AgentRole.PERSONAL if parent_id is None else AgentRole.WORKSPACE,
            operation_id=OperationId("create-child"),
            title="Child",
            instructions="",
            initial_responsible=child_endpoint,
            parent_endpoint=parent_endpoint,
            initial_declarations=ContextDeclarations(),
        )
        directory = admit_context_intent(
            directory, child_intent, MessageId("child-intent")
        )
        opened_child = await supervisor.ensure_context(directory.entries[-1])
        directory = acknowledge_context_ready(
            directory, child_id, MessageId("child-intent"), opened_child
        )
        parent, child = (
            await supervisor.snapshot(parent_id),
            await supervisor.snapshot(child_id),
        )
        assert child.record.declarations.plugin_bindings == ()
        assert child.definition_pins == ()
        await supervisor.submit(
            child_id,
            Command(
                command_id=CommandId("invoke"),
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=RunInvocation(
                        context_id=child_id,
                        run_id=RunId("first"),
                        operation_id=OperationId("invoke"),
                    ),
                    lineage=ContextLineage(nodes=(parent.record, child.record)),
                    message_id=MessageId("run-admitted"),
                    occurred_at=OccurredAt(2),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test"),
                    ),
                    configuration=resolve_context(
                        ContextLineage(nodes=(parent.record, child.record))
                    ),
                    responsible=read_responsible(child),
                    system_recovery_ceiling=3,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        definition = supervisor.artifacts_for(
            child_id
        ).message_definitions.resolve_current(
            parse_message_name("plugin.weather.forecast_ready")
        )
        assert definition.decode_payload(
            {"summary": "Ready"}, from_version=definition.schema_version
        ).model_dump() == {"summary": "Ready"}
        assert (
            await supervisor.snapshot(child_id)
        ).record.declarations.plugin_bindings == ()
