"""Published CAS versions traverse real Context transactions into immutable Step inputs."""

from contextlib import AsyncExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import read_responsible, responsible_descriptor
from helpers.instance_state import build_empty_instance_state
from helpers.native_creation_scenario import acquired_publication_view
from helpers.plugin_message_package import stored_message_declarations
from perdura.abi.context import ReferenceMode
from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.reference_input import (
    ReferenceInputKind,
    StepReferenceAvailable,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.context_reference_delivery import ContextReferenceDelivery
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
    ContextRuntimeView,
)
from perdura.app.context_step_admission import ContextStepAdmission
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_shared_root,
)
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.plugin.message_definition_package import ResourcePluginPackageReader
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_artifacts import NativeContextArtifactsFactory
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_reference_inputs import ContextReferenceInputs
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_submission_files import (
    ContextSubmissionFileAccess,
    NativePublicationFileSource,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.export_commands import (
    ATTACH_CONTEXT_REFERENCE,
    PUBLISH_CONTEXT_EXPORT,
    AttachContextReference,
    PublishContextExport,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.security_commands import (
    ChangeContextPermissions,
    ChangeContextResourceGrants,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.definitions import ResourceCommandDependencies
from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.kernel.run.commands import RecordStepExit, RunContinue, StartRun, StartStep
from perdura.kernel.run.definitions import RECORD_STEP_EXIT, START_RUN, START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    ExportId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("reference-test"),
)
_SENDER = ContextId("source")
_READER = ContextId("reader")
_EXPORT = ExportId("report")
_RUN = RunId("read-run")


def _resource_state(state: BaseModel, scope: ResourceScope):
    if not isinstance(state, ContextState) or scope is not ResourceScope.CONTEXT:
        raise ValueError("Expected the actual Context resource owner")
    return state.resources


def _verify(root: Path, record: ResourceRecord, state: BaseModel) -> bool:
    if not isinstance(state, ContextState):
        raise ValueError("Expected the actual Context resource owner")
    return ContentAddressedResourceStore(
        context_resources_root(root, state.record.context_id)
    ).verify(record)


class ReferenceRuntime:
    def __init__(self) -> None:
        registry = builtin_registry()
        dispatcher = VFSDispatcher()
        self._view = ContextPluginRuntimeView(
            registry=registry,
            driver_registry=RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher=dispatcher,
            package_roots=(),
        )

    async def ensure(self, configuration: ResolvedContext) -> None:
        raise ValueError(
            "Reference input admission must not initialize unrelated plugins"
        )

    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView:
        return self._view


@dataclass(frozen=True)
class SourceReads:
    contexts: ContextSupervisor
    resources: ContextResourceServices

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        return await self.contexts.snapshot(context_id)

    async def get_message(self, context_id, message_id):
        return await self.contexts.get_message(context_id, message_id)

    def context_resource_service(self, context_id):
        return self.resources(context_id)


@dataclass(frozen=True)
class Commands:
    contexts: ContextSupervisor
    coordinator: ContextAdmissionCoordinator

    async def submit_held(self, context_id, command, *, deadline):
        self.coordinator.require_held()
        return await self.contexts.submit(context_id, command, deadline=deadline)


@pytest.mark.anyio
@pytest.mark.parametrize("all_granted", [False, True])
async def test_live_and_pinned_inputs_keep_delivered_bytes_and_recheck_future_access(
    tmp_path: Path, all_granted: bool
) -> None:
    instance = build_empty_instance_state()
    factory = NativeContextArtifactsFactory(
        message_declarations=stored_message_declarations,
        instance_state=lambda: instance,
        instance_package_reader=ResourcePluginPackageReader(
            state_selector=lambda state, scope: state.resources,
            store=ContentAddressedResourceStore(tmp_path / "catalog"),
            scope=ResourceScope.INSTANCE,
        ),
        builtin_package_identities=frozenset(),
        builtin_definitions=(),
        builtin_presentations=(),
        resource_dependencies=ResourceCommandDependencies(
            state_selector=_resource_state,
            integrity_validator=partial(_verify, tmp_path),
        ),
        execution_config=StepExecutionConfig(runtime_operation_timeout_seconds=5),
        skill_is_effective=no_effective_skills,
        delivery_policies=fixture_delivery_policy,
    )
    directory = ContextDirectory()
    hub = LogAdvanceHub(location="Reference test")
    contexts = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        activity=hub,
        directory=lambda: directory,
        artifacts=factory,
        clock=lambda: OccurredAt(1),
        mailbox_capacity=8,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    async with contexts.running(), AsyncExitStack() as retained_native:
        for owner in (_SENDER, _READER):
            grants = (
                ()
                if owner == _READER
                else (
                    ContextResourceGrant(
                        resource=SharedContextResource.EXPORT,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=_READER,
                        export_id=_EXPORT,
                        access=FileAccess.READ_ONLY,
                    ),
                    ContextResourceGrant(
                        resource=SharedContextResource.CONTEXT,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=_READER,
                        export_id=None,
                        access=FileAccess.READ_WRITE,
                    ),
                )
            )
            directory = admit_context_intent(
                directory,
                ContextProvisioningIntent(
                    context_id=owner,
                    parent_context_id=None if owner == _SENDER else _SENDER,
                    layer=AgentRole.PERSONAL
                    if owner == _SENDER
                    else AgentRole.WORKSPACE,
                    operation_id=OperationId(str(owner)),
                    title=str(owner),
                    instructions="",
                    initial_responsible=responsible_descriptor(owner),
                    parent_endpoint=None
                    if owner == _SENDER
                    else responsible_descriptor(_SENDER),
                    initial_declarations=ContextDeclarations(
                        resource_grants=grants,
                        permissions=materialize_permission_rules(
                            PermissionRulesDraft(
                                rules=(
                                    (
                                        ObjectPermissionRuleDraft(
                                            object=AllPermissionObjects(
                                                instance_id=LOCAL_INSTANCE_ID
                                            ),
                                            level=PermissionLevel.READ_WRITE,
                                            lifetime=PermissionRuleLifetime.CONTINUING,
                                        ),
                                    )
                                    if all_granted and owner == _SENDER
                                    else ()
                                )
                            ),
                            context_id=owner,
                            goal_epoch=0,
                            command_id=CommandId(f"initial-permissions:{owner}"),
                        ),
                    ),
                ),
                MessageId(f"provision-{owner}"),
            )
            entry = directory.entries[-1]
            opened = await contexts.ensure_context(entry)
            directory = acknowledge_context_ready(
                directory, owner, entry.provisioning_message_id, opened
            )
        resources = ContextResourceServices(
            tmp_path, contexts, partial(create_local_deadline, 5)
        )
        coordinator = ContextAdmissionCoordinator()
        exports = ContextExportReads(
            port=SourceReads(contexts, resources), coordinator=coordinator
        )
        queries = ContextRuntimeQueries(
            contexts,
            coordinator=coordinator,
            defaults=ExecutionSettings(),
            materializer=ReferenceRuntime(),
        )
        admission = ContextStepAdmission(
            contexts=contexts,
            commands=Commands(contexts, coordinator),
            coordinator=coordinator,
            configurations=queries,
            references=ContextReferenceDelivery(
                exports=exports, inputs=ContextReferenceInputs(tmp_path)
            ),
            deadline=partial(create_local_deadline, 5),
        )

        async def submit(owner, identity, name, data):
            return await contexts.submit(
                owner,
                Command(command_id=CommandId(identity), name=name, data=data),
                deadline=create_local_deadline(5),
            )

        versions = []
        for index, content in enumerate((b"A.bytes", b"B.bytes")):
            resource = await resources(_SENDER).register(
                idempotency_key=IdempotencyKey(f"bytes-{index}"),
                data=content,
                media_type=MediaType("text/plain"),
                occurred_at=OccurredAt(2),
            )
            version = MessageId(f"published-{index}")
            await submit(
                _SENDER,
                f"publish-{index}",
                PUBLISH_CONTEXT_EXPORT,
                PublishContextExport(
                    context_id=_SENDER,
                    export_id=_EXPORT,
                    resource_id=resource,
                    label="Report",
                    expected_version=None if not versions else versions[-1],
                    message_id=version,
                    occurred_at=OccurredAt(3 + index),
                    source=_SOURCE,
                ),
            )
            versions.append(version)
            if index == 0:
                for mode in ReferenceMode:
                    reference = ReferenceRecord(
                        reference_id=MessageId(mode.value),
                        owner_context_id=_READER,
                        source_context_id=_SENDER,
                        export_id=_EXPORT,
                        mode=mode,
                        version=version if mode is ReferenceMode.PINNED else None,
                        label=mode.value,
                    )
                    await submit(
                        _READER,
                        f"attach-{mode.value}",
                        ATTACH_CONTEXT_REFERENCE,
                        AttachContextReference(
                            reference=reference,
                            message_id=reference.reference_id,
                            occurred_at=OccurredAt(4),
                            source=_SOURCE,
                        ),
                    )
        state = await contexts.snapshot(_READER)
        await submit(
            _READER,
            "admit",
            ADMIT_RUN,
            AdmitRun(
                invocation=RunInvocation(
                    context_id=_READER, run_id=_RUN, operation_id=OperationId("invoke")
                ),
                lineage=ContextLineage(
                    nodes=((await contexts.snapshot(_SENDER)).record, state.record)
                ),
                configuration=resolve_context(
                    ContextLineage(
                        nodes=((await contexts.snapshot(_SENDER)).record, state.record)
                    ),
                    defaults=ExecutionSettings(),
                ),
                responsible=read_responsible(state),
                message_id=MessageId("admitted"),
                occurred_at=OccurredAt(6),
                source=_SOURCE,
                system_recovery_ceiling=3,
            ),
        )
        await submit(
            _READER,
            "start",
            START_RUN,
            StartRun(
                context_id=_READER,
                run_id=_RUN,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(CommandId("start")),
                message_id=MessageId("started"),
                occurred_at=OccurredAt(7),
                source=_SOURCE,
            ),
        )
        current = await contexts.snapshot(_READER)
        lane = pending_lane_from(contexts.artifacts_for(_READER).message_definitions)
        command = Command(
            command_id=CommandId("step"),
            name=START_STEP,
            data=StartStep(
                context_id=_READER,
                run_id=_RUN,
                step_id=StepId("exact-step"),
                seq=StepSeq(0),
                attempt=1,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    current, current.run(_RUN), StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    current,
                    current.run(_RUN),
                    lane,
                    contexts.artifacts_for(_READER).message_definitions,
                ),
                mode=StepMode.NORMAL,
                message_id=MessageId("step-started"),
                occurred_at=OccurredAt(8),
                source=_SOURCE,
            ),
        )
        receipt = await admission(command)
        step = (await contexts.snapshot(_READER)).step(StepId("exact-step"))
        delivered = {item.label: item for item in step.reference_inputs}
        for label, content, version in [
            ("pinned", b"A.bytes", versions[0]),
            ("live", b"B.bytes", versions[1]),
        ]:
            binding = delivered[label]
            assert isinstance(binding, StepReferenceAvailable)
            assert binding.version == version
            assert (
                context_shared_root(tmp_path, _READER) / binding.relative_path
            ).read_bytes() == content
        caller = ContextCaller(
            context_id=_READER, run_id=_RUN, operation_id=OperationId("publish-result")
        )
        live_input = delivered["live"]
        assert isinstance(live_input, StepReferenceAvailable)
        input_path = str(
            context_shared_root(tmp_path, _READER) / live_input.relative_path
        )
        request_arguments = {
            "context_id": _READER,
            "title": "Shared result",
            "files": [input_path],
            "work_item_id": "result-work",
        }
        await submit(
            _READER,
            "request-publication",
            RECORD_SYSCALL_REQUEST,
            RecordSyscallRequest(
                host_handle_source_operation_id=None,
                context_id=_READER,
                run_id=_RUN,
                operation_id=caller.operation_id,
                origin=StepOperationOrigin(step_id=StepId("exact-step")),
                request=SyscallRequest(
                    name=SyscallName("work.complete"),
                    result_authority=MessageAuthority.RUNTIME,
                    tool_name=None,
                    invocation_key=None,
                    arguments=request_arguments,
                ),
                message_id=MessageId("publication-requested"),
                occurred_at=OccurredAt(8),
                deadline_at=OccurredAt(60),
            ),
        )
        await submit(
            _READER,
            "execute-publication",
            RECORD_SYSCALL_EXECUTION_STARTED,
            RecordSyscallExecutionStarted(
                operation_id=caller.operation_id,
                message_id=MessageId("publication-executing"),
                occurred_at=OccurredAt(8),
            ),
        )
        commands = Commands(contexts, coordinator)
        access = LocalContextExecutionAccess(
            instance_root=tmp_path,
            contexts=contexts,
            commands=commands,
            configurations=queries,
            coordinator=coordinator,
            deadline=partial(create_local_deadline, 5),
        )
        filesystems = CurrentRunFilesystem(
            contexts=contexts,
            configurations=queries,
            coordinator=coordinator,
            directories=contexts.directories,
        )
        current = await contexts.snapshot(_READER)
        views = NativeFilesystemViews()
        await retained_native.enter_async_context(
            acquired_publication_view(
                root=tmp_path,
                context_id=_READER,
                run_id=_RUN,
                contexts=contexts,
                configurations=queries,
                coordinator=coordinator,
                filesystems=filesystems,
                views=views,
            )
        )
        publication_source = NativePublicationFileSource(
            access=access,
            coordinator=coordinator,
            configurations=queries,
            filesystems=filesystems,
            views=views,
            clock=lambda: OccurredAt(8),
        )
        files = ContextSubmissionFileAccess(
            access=access, coordinator=coordinator, source=publication_source
        )
        async with coordinator.hold():
            selected_source = await publication_source.read_publication_held(
                caller, input_path
            )
        async with coordinator.hold():
            frozen = await files.read_held(caller, input_path)
        assert frozen.content == b"B.bytes"
        assert frozen.location == selected_source.location
        assert (await contexts.snapshot(_SENDER)).runs == ()
        parent = await contexts.snapshot(_SENDER)
        permitted = parent.record.declarations.permissions
        refusing = materialize_permission_rules(
            PermissionRulesDraft(
                rules=(
                    *(
                        ObjectPermissionRuleDraft(
                            id=rule.id,
                            object=rule.object,
                            level=rule.level,
                            lifetime=rule.lifetime,
                        )
                        for rule in permitted.rules
                    ),
                    ObjectPermissionRuleDraft(
                        object=FilesystemPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            namespace=FilesystemNamespace.TASK,
                            owner_context_id=_READER,
                            path=f"/agent/{live_input.relative_path}",
                        ),
                        level=PermissionLevel.NONE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    ),
                )
            ),
            context_id=_SENDER,
            goal_epoch=parent.record.permission_goal_epoch,
            command_id=CommandId("deny-publication-read"),
            existing=permitted.rules,
        )
        await submit(
            _SENDER,
            "deny-publication-read",
            CommandName("context.change_permissions"),
            ChangeContextPermissions(
                context_id=_SENDER,
                expected_revision=parent.record.revision,
                permissions=refusing,
                edit_intent_digest=None,
                message_id=MessageId("publication-denied"),
                occurred_at=OccurredAt(9),
                source=_SOURCE,
            ),
        )
        async with coordinator.hold():
            assert (await files.read_held(caller, input_path)).content == b"B.bytes"
        parent = await contexts.snapshot(_SENDER)
        await submit(
            _SENDER,
            "release-publication-deny",
            CommandName("context.change_permissions"),
            ChangeContextPermissions(
                context_id=_SENDER,
                expected_revision=parent.record.revision,
                permissions=permitted,
                edit_intent_digest=None,
                message_id=MessageId("publication-deny-released"),
                occurred_at=OccurredAt(9),
                source=_SOURCE,
            ),
        )
        async with coordinator.hold():
            assert (await files.read_held(caller, input_path)).content == b"B.bytes"
        resource_c = await resources(_SENDER).register(
            idempotency_key=IdempotencyKey("bytes-c"),
            data=b"C.bytes",
            media_type=MediaType("text/plain"),
            occurred_at=OccurredAt(9),
        )
        await submit(
            _SENDER,
            "publish-c",
            PUBLISH_CONTEXT_EXPORT,
            PublishContextExport(
                context_id=_SENDER,
                export_id=_EXPORT,
                resource_id=resource_c,
                label="Report",
                expected_version=versions[-1],
                message_id=MessageId("published-c"),
                occurred_at=OccurredAt(10),
                source=_SOURCE,
            ),
        )
        live = delivered["live"]
        assert isinstance(live, StepReferenceAvailable)
        assert (
            context_shared_root(tmp_path, _READER) / live.relative_path
        ).read_bytes() == b"B.bytes"

        async def finish(index: int):
            await submit(
                _READER,
                f"finish-{index}",
                RECORD_STEP_EXIT,
                RecordStepExit(
                    context_id=_READER,
                    run_id=_RUN,
                    step_id=StepId("exact-step" if index == 0 else f"step-{index}"),
                    attempt=1,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    ),
                    transition=RunContinue(),
                    message_id=MessageId(f"ended-{index}"),
                    occurred_at=OccurredAt(11 + index),
                    source=_SOURCE,
                ),
            )

        async def next_step(index: int):
            current = await contexts.snapshot(_READER)
            return Command(
                command_id=CommandId(f"next-{index}"),
                name=START_STEP,
                data=StartStep(
                    context_id=_READER,
                    run_id=_RUN,
                    step_id=StepId(f"step-{index}"),
                    seq=StepSeq(index),
                    attempt=1,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        current, current.run(_RUN), StepMode.NORMAL, lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        current,
                        current.run(_RUN),
                        lane,
                        contexts.artifacts_for(_READER).message_definitions,
                    ),
                    mode=StepMode.NORMAL,
                    message_id=MessageId(f"started-{index}"),
                    occurred_at=OccurredAt(13 + index),
                    source=_SOURCE,
                ),
            )

        await finish(0)
        await admission(await next_step(1))
        next_inputs = (
            (await contexts.snapshot(_READER)).step(StepId("step-1")).reference_inputs
        )
        next_versions = {
            item.label: item.version
            for item in next_inputs
            if isinstance(item, StepReferenceAvailable)
        }
        assert next_versions == {
            "live": MessageId("published-c"),
            "pinned": versions[0],
        }
        source = await contexts.snapshot(_SENDER)
        await submit(
            _SENDER,
            "revoke",
            CommandName("context.change_resource_grants"),
            ChangeContextResourceGrants(
                context_id=_SENDER,
                expected_revision=source.record.revision,
                resource_grants=(),
                message_id=MessageId("revoked"),
                occurred_at=OccurredAt(9),
                source=_SOURCE,
            ),
        )
        assert await admission(command) == receipt
        await finish(1)
        await admission(await next_step(2))
        denied = (
            (await contexts.snapshot(_READER)).step(StepId("step-2")).reference_inputs
        )
        assert {item.kind for item in denied} == {ReferenceInputKind.ACCESS_DENIED}
        async with coordinator.hold():
            for reference in (await contexts.snapshot(_READER)).references:
                with pytest.raises(ContextAccessDenied):
                    await exports.resolve_held(reference)
        assert all(
            item.kind is ReferenceInputKind.AVAILABLE for item in step.reference_inputs
        )
        with pytest.raises(CommandIdReuseDetected):
            await admission(
                command.model_copy(
                    update={
                        "data": command.data.model_copy(
                            update={"step_id": StepId("changed")}
                        )
                    }
                )
            )
    await hub.aclose()
