"""Native SQLite and Context Actor fixtures for diagnostics behavior tests."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import anyio
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands
from helpers.context_execution import (
    bind_responsible,
    read_responsible,
    responsible_descriptor,
)
from helpers.instance_state import build_empty_instance_state
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.definitions import (
    ADMIT_RUN,
    context_message_definitions,
    select_context_resources,
)
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    RequestContextClose,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CREATE_WORK,
    REGISTER_WORK_WAIT,
    START_WORK,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_interruption import StepExecutionEvidence
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ProvisionContext,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceStoreLocator,
)
from perdura.kernel.run.commands import FailRun, StartRun
from perdura.kernel.run.definitions import START_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import BaseModel
from returns.result import Result, Success


@dataclass(frozen=True)
class Publication:
    message: Message
    definitions: tuple[MessageDefinition, ...] = ()
    presentations: tuple[MessagePresentationRegistration, ...] = ()


class Publications:
    async def load(self, message: Message, state: BaseModel) -> Publication:
        if not isinstance(state, ContextState) or state.definition_pins:
            raise ValueError("Diagnostic fixture admits no pinned package definitions")
        return Publication(message=message)


def seed_message_log(
    store_root: Path,
    *,
    context_id: str,
    run_id: str | None = None,
    run_ids: tuple[str, ...] = (),
    include_resource: bool = False,
    goal: str = "",
    provisioning_message_id: MessageId | None = None,
    parent_context_id: str | None = None,
    layer: AgentRole = AgentRole.PERSONAL,
    fail_runs: bool = False,
    close: bool = False,
    include_wait: bool = False,
    failure_summary: str = "Diagnostic fixture completed",
    ancestor_records: tuple[ContextRecord, ...] = (),
) -> Path:
    selected = run_ids if run_id is None else (run_id,)
    if not selected or (run_ids and run_id is not None):
        raise ValueError("Supply run_id or a non-empty run_ids tuple")
    return anyio.run(
        _seed,
        store_root,
        ContextId(context_id),
        tuple(RunId(value) for value in selected),
        include_resource,
        goal,
        provisioning_message_id,
        None if parent_context_id is None else ContextId(parent_context_id),
        layer,
        fail_runs,
        close,
        include_wait,
        failure_summary,
        ancestor_records,
    )


async def _seed(
    store_root: Path,
    context_id: ContextId,
    run_ids: tuple[RunId, ...],
    include_resource: bool,
    goal: str,
    provisioning_message_id: MessageId | None,
    parent_context_id: ContextId | None,
    layer: AgentRole,
    fail_runs: bool,
    close: bool,
    include_wait: bool,
    failure_summary: str,
    ancestor_records: tuple[ContextRecord, ...],
) -> Path:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=parent_context_id,
                layer=layer,
                title="Diagnostics",
                goal=goal,
                opened_message_id=MessageId("opened"),
                provisioning_message_id=provisioning_message_id,
            ),
        )
    )
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    commands = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        commands.register(definition)
    for definition in resource_command_definitions(
        ResourceScope.CONTEXT,
        ResourceCommandDependencies(
            state_selector=select_context_resources,
            integrity_validator=lambda record, state: record.digest
            == sha256(b"abc").hexdigest(),
        ),
    ):
        commands.register(definition)
    commands.close()
    path = context_store_path(store_root, context_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        initial_plan=plan_initial_context_state(state),
    )
    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=log,
        initial_state=state,
        commands=commands,
        message_definitions=definitions,
        publication_installer=installer,
        publication_loader=Publications(),
        observer=LogAdvanceHub(location="Diagnostic fixture"),
        on_fault=faults.append,
        mailbox_capacity=8,
        shutdown_timeout_seconds=5,
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("diagnostic-test"),
    )
    lineage = ContextLineage(nodes=(*ancestor_records, state.record))
    should_fail = fail_runs or close or len(run_ids) > 1
    async with actor.running():
        for run_id in run_ids:
            state = actor.state
            lineage = ContextLineage(nodes=(*ancestor_records, state.record))
            await actor.ref.ask(
                Command(
                    command_id=CommandId(f"admit-{run_id}"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=context_id,
                            run_id=run_id,
                            operation_id=OperationId(f"invocation-{run_id}"),
                        ),
                        lineage=lineage,
                        configuration=resolve_context(lineage),
                        responsible=read_responsible(state),
                        message_id=MessageId(f"admitted-{run_id}"),
                        occurred_at=OccurredAt(1),
                        source=source,
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=actor_test_deadline(),
            )
            await actor.ref.ask(
                Command(
                    command_id=CommandId(f"start-{run_id}"),
                    name=START_RUN,
                    data=StartRun(
                        context_id=context_id,
                        run_id=run_id,
                        message_id=MessageId(f"started-{run_id}"),
                        occurred_at=OccurredAt(2),
                        source=source,
                        opening_facts=RunOpeningFacts(),
                        opening_brief_message_ids=opening_brief_message_ids(
                            CommandId(f"start-{run_id}")
                        ),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
            if include_wait and run_id == run_ids[0]:
                await _register_diagnostic_wait(
                    actor,
                    context_id=context_id,
                    run_id=run_id,
                    source=source,
                )
            if should_fail:
                await actor.ref.ask(
                    Command(
                        command_id=CommandId(f"finish-{run_id}"),
                        name="run.fail",
                        data=FailRun(
                            context_id=context_id,
                            run_id=run_id,
                            message_id=MessageId(f"finished-{run_id}"),
                            occurred_at=OccurredAt(10),
                            source=source,
                            error=RunFailure(
                                category=ErrorCategory.SANDBOX_FAILED,
                                developer=DeveloperDiagnostic(summary=failure_summary),
                                agent_sentence="Diagnostic fixture completed",
                                exit_code=1,
                            ),
                            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                            execution_evidence=StepExecutionEvidence(
                                code_began=False, outcome_unknown_operation_ids=()
                            ),
                        ),
                    ),
                    deadline=actor_test_deadline(),
                )
        if close:
            await _close_context(actor, context_id=context_id, source=source)
        if include_resource:
            digest = sha256(b"abc").hexdigest()
            locator = f"sha256/{digest[:2]}/{digest}"
            content = context_resources_root(store_root, context_id) / locator
            content.parent.mkdir(parents=True, exist_ok=True)
            content.write_bytes(b"abc")
            await actor.ref.ask(
                Command(
                    command_id=CommandId("resource"),
                    name=register_resource_command_name(ResourceScope.CONTEXT),
                    data=RegisterResource(
                        record=ResourceRecord(
                            resource_id=ResourceId("resource-1"),
                            digest=ResourceDigest(digest),
                            size=ByteCount(3),
                            media_type=MediaType("text/plain"),
                            locator=ResourceStoreLocator(locator),
                        ),
                        message_id=MessageId("resource-registered"),
                        occurred_at=OccurredAt(3),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
    assert faults == []
    return path


_WAIT_MESSAGE_ID = "wait-registered"
_AWAITED_MESSAGE_ID = "awaited-message"


async def _register_diagnostic_wait(
    actor: ContextActor,
    *,
    context_id: ContextId,
    run_id: RunId,
    source: RuntimeMessageSource,
) -> None:
    work_item_id = WorkItemId("diagnostic-work")
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"create-work-{run_id}"),
            name=CREATE_WORK,
            data=CreateWorkItem(
                work_item_id=work_item_id,
                context_id=context_id,
                goal="Diagnose the failed child",
                initial_refs=(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId(f"work-created-{run_id}"),
                occurred_at=OccurredAt(4),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"start-work-{run_id}"),
            name=START_WORK,
            data=StartWorkItem(
                work_item_id=work_item_id,
                message_id=MessageId(f"work-started-{run_id}"),
                occurred_at=OccurredAt(5),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"wait-{run_id}"),
            name=REGISTER_WORK_WAIT,
            data=RegisterWorkWait(
                run_id=run_id,
                work_item_id=work_item_id,
                wait=MessageWorkWait(
                    matches=(MessageMatch(reply_to=MessageId(_AWAITED_MESSAGE_ID)),)
                ),
                message_id=MessageId(_WAIT_MESSAGE_ID),
                occurred_at=OccurredAt(6),
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _close_context(
    actor: ContextActor,
    *,
    context_id: ContextId,
    source: RuntimeMessageSource,
) -> None:
    revision = actor.state.record.revision
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"request-close-{context_id}"),
            name=REQUEST_CONTEXT_CLOSE,
            data=RequestContextClose(
                context_id=context_id,
                expected_revision=revision,
                message_id=MessageId("close-requested"),
                occurred_at=OccurredAt(20),
                source=source,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    revision = actor.state.record.revision
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"finalize-close-{context_id}"),
            name=FINALIZE_CONTEXT_CLOSE,
            data=FinalizeContextClose(
                context_id=context_id,
                expected_revision=revision,
                message_id=MessageId("context-closed"),
                occurred_at=OccurredAt(21),
                source=source,
            ),
        ),
        deadline=actor_test_deadline(),
    )


@dataclass(frozen=True)
class CanonicalContextTree:
    personal: str
    root: str
    failed_child: str
    grandchild: str
    closed_child: str
    missing_child: str
    corrupt_child: str
    sibling: str
    root_run_id: str
    failed_run_id: str
    grandchild_run_id: str
    closed_run_id: str
    sibling_run_id: str
    failure_message_id: str
    wait_message_id: str
    awaited_message_id: str
    operation_id: str


def _lineage_record(
    context_id: str, parent_id: str | None, layer: AgentRole
) -> ContextRecord:
    return ContextRecord(
        context_id=ContextId(context_id),
        parent_context_id=None if parent_id is None else ContextId(parent_id),
        layer=layer,
        title=context_id,
        goal=f"Diagnose {context_id}",
        opened_message_id=MessageId("opened"),
    )


def _resource_is_valid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


class _NoDirectoryPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "diagnostic directory fixture received an unexpected publication "
            f"message_id={message.meta.id!r}"
        )


class _DirectoryObserver:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


def _provision_command(
    context_id: str,
    parent_id: str | None,
    layer: AgentRole,
    occurred_at: float,
) -> Command:
    parent = None if parent_id is None else ContextId(parent_id)
    return Command(
        command_id=CommandId(f"provision-{context_id}"),
        name=PROVISION_CONTEXT,
        data=ProvisionContext(
            intent=ContextProvisioningIntent(
                context_id=ContextId(context_id),
                parent_context_id=parent,
                layer=layer,
                operation_id=OperationId(f"create-{context_id}"),
                title=context_id,
                goal=f"Diagnose {context_id}",
                initial_responsible=responsible_descriptor(ContextId(context_id)),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=(
                    None if parent is None else responsible_descriptor(parent)
                ),
            ),
            message_id=MessageId(f"provision-{context_id}"),
            occurred_at=OccurredAt(occurred_at),
        ),
    )


def _acknowledge_command(context_id: str, occurred_at: float) -> Command:
    return Command(
        command_id=CommandId(f"acknowledge-{context_id}"),
        name=ACKNOWLEDGE_CONTEXT,
        data=AcknowledgeContext(
            context_id=ContextId(context_id),
            provisioning_message_id=MessageId(f"provision-{context_id}"),
            opened_message_id=MessageId("opened"),
            message_id=MessageId(f"acknowledge-{context_id}"),
            occurred_at=OccurredAt(occurred_at),
        ),
    )


async def _seed_directory(
    store_root: Path,
    specs: tuple[tuple[str, str | None, AgentRole], ...],
) -> None:
    path = instance_message_log_path(store_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap = build_instance_message_definitions()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    occurred_at = 1.0
    async with InstanceActor.running(
        message_log=message_log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=_resource_is_valid,
        ),
        message_definitions=definitions,
        publication_loader=_NoDirectoryPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_DirectoryObserver(),
        mailbox_capacity=8,
    ) as actor:
        for context_id, parent_id, layer in specs:
            await actor.ref.ask(
                _provision_command(context_id, parent_id, layer, occurred_at),
                deadline=actor_test_deadline(),
            )
            occurred_at += 1
            await actor.ref.ask(
                _acknowledge_command(context_id, occurred_at),
                deadline=actor_test_deadline(),
            )
            occurred_at += 1


def replace_seeded_context_store(
    store_root: Path,
    *,
    context_id: str,
    run_id: str,
    parent_context_id: str | None,
    provisioning_message_id: str,
    layer: AgentRole,
    ancestors: tuple[tuple[str, str | None, AgentRole], ...] = (),
) -> None:
    """Replace one Context store and leave the Instance directory unchanged."""

    path = context_store_path(store_root, ContextId(context_id))
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{path}{suffix}")
        if candidate.is_file():
            candidate.unlink()
    seed_message_log(
        store_root,
        context_id=context_id,
        run_id=run_id,
        parent_context_id=parent_context_id,
        provisioning_message_id=MessageId(provisioning_message_id),
        layer=layer,
        ancestor_records=tuple(
            _lineage_record(ancestor_id, ancestor_parent, ancestor_layer)
            for ancestor_id, ancestor_parent, ancestor_layer in ancestors
        ),
    )


def seed_canonical_context_tree(
    store_root: Path,
    *,
    failure_summary: str = "Diagnostic fixture completed",
) -> CanonicalContextTree:
    """Provision one directory and the stores a subtree export must tell apart.

    Membership is the committed Instance directory. The missing child has no
    store. The corrupt child has a store that is not a readable MessageLog.
    The grandchild sits under the failed child. The sibling shares Personal
    with the root and is not a descendant. Each store's provisioning message
    is the directory entry's ``provision-{context_id}``.
    """

    personal = "personal"
    root = "workspace"
    failed_child = "failed-child"
    grandchild = "grandchild"
    closed_child = "closed-child"
    missing_child = "missing-child"
    corrupt_child = "corrupt-child"
    sibling = "sibling"
    failed_run_id = "failed-run"
    grandchild_run_id = "grandchild-run"
    specs = (
        (personal, None, AgentRole.PERSONAL),
        (root, personal, AgentRole.WORKSPACE),
        (failed_child, root, AgentRole.CHILD),
        (grandchild, failed_child, AgentRole.CHILD),
        (closed_child, root, AgentRole.CHILD),
        (missing_child, root, AgentRole.CHILD),
        (corrupt_child, root, AgentRole.CHILD),
        (sibling, personal, AgentRole.WORKSPACE),
    )
    anyio.run(_seed_directory, store_root, specs)
    personal_record = _lineage_record(personal, None, AgentRole.PERSONAL)
    workspace_record = _lineage_record(root, personal, AgentRole.WORKSPACE)
    failed_record = _lineage_record(failed_child, root, AgentRole.CHILD)

    def _store(
        context_id: str,
        run_id: str,
        parent_id: str | None,
        layer: AgentRole,
        ancestors: tuple[ContextRecord, ...],
        *,
        fail_runs: bool = False,
        close: bool = False,
        include_wait: bool = False,
    ) -> None:
        seed_message_log(
            store_root,
            context_id=context_id,
            run_id=run_id,
            parent_context_id=parent_id,
            layer=layer,
            provisioning_message_id=MessageId(f"provision-{context_id}"),
            ancestor_records=ancestors,
            fail_runs=fail_runs,
            close=close,
            include_wait=include_wait,
            failure_summary=failure_summary,
        )

    _store(root, "root-run", personal, AgentRole.WORKSPACE, (personal_record,))
    _store(
        failed_child,
        failed_run_id,
        root,
        AgentRole.CHILD,
        (personal_record, workspace_record),
        fail_runs=True,
        include_wait=True,
    )
    _store(
        grandchild,
        grandchild_run_id,
        failed_child,
        AgentRole.CHILD,
        (personal_record, workspace_record, failed_record),
    )
    _store(
        closed_child,
        "closed-run",
        root,
        AgentRole.CHILD,
        (personal_record, workspace_record),
        close=True,
    )
    _store(
        corrupt_child,
        "corrupt-run",
        root,
        AgentRole.CHILD,
        (personal_record, workspace_record),
    )
    _store(
        sibling,
        "sibling-run",
        personal,
        AgentRole.WORKSPACE,
        (personal_record,),
    )
    corrupt_path = context_store_path(store_root, ContextId(corrupt_child))
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{corrupt_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    corrupt_path.write_bytes(b"not-a-sqlite-database")
    return CanonicalContextTree(
        personal=personal,
        root=root,
        failed_child=failed_child,
        grandchild=grandchild,
        closed_child=closed_child,
        missing_child=missing_child,
        corrupt_child=corrupt_child,
        sibling=sibling,
        root_run_id="root-run",
        failed_run_id=failed_run_id,
        grandchild_run_id=grandchild_run_id,
        closed_run_id="closed-run",
        sibling_run_id="sibling-run",
        failure_message_id=f"finished-{failed_run_id}",
        wait_message_id=_WAIT_MESSAGE_ID,
        awaited_message_id=_AWAITED_MESSAGE_ID,
        operation_id=f"invocation-{failed_run_id}",
    )
