"""Native SQLite and Context Actor fixtures for diagnostics behavior tests."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import anyio
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import (
    responsible_descriptor,
)
from helpers.instance_actor import running_instance
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.work.commands import (
    CREATE_WORK,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_commands import (
    ACKNOWLEDGE_CONTEXT,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ProvisionContext,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.context_rows import context_resource_commands
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceStoreLocator,
)
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    WorkItemId,
)
from pydantic import BaseModel


def seed_message_log(
    store_root: Path,
    *,
    context_id: str,
    run_id: str | None = None,
    run_ids: tuple[str, ...] = (),
    include_resource: bool = False,
    provisioning_message_id: MessageId | None = None,
    parent_context_id: str | None = None,
    layer: AgentRole = AgentRole.PERSONAL,
    fail_runs: bool = False,
    close: bool = False,
    include_work: bool = False,
    failure_summary: str = "Diagnostic fixture completed",
    instructions: str | None = None,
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
        provisioning_message_id,
        None if parent_context_id is None else ContextId(parent_context_id),
        layer,
        fail_runs,
        close,
        include_work,
        failure_summary,
        instructions,
    )


async def _seed(
    store_root: Path,
    context_id: ContextId,
    run_ids: tuple[RunId, ...],
    include_resource: bool,
    provisioning_message_id: MessageId | None,
    parent_context_id: ContextId | None,
    layer: AgentRole,
    fail_runs: bool,
    close: bool,
    include_work: bool,
    failure_summary: str,
    instructions: str | None,
) -> Path:
    path = context_store_path(store_root, context_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    context = await open_lived_context(
        path,
        context_id=context_id,
        parent=parent_context_id,
        layer=layer,
        provisioned_by=provisioning_message_id or MessageId("provisioned"),
    )
    if instructions is not None:
        await context.is_told(instructions)
    should_fail = fail_runs or close or len(run_ids) > 1
    for run_id in run_ids:
        heard = await context.hears(f"Diagnose {context_id} for {run_id}")
        inference = await context.answers(heard, inference_id=str(run_id))
        if include_work and run_id == run_ids[0]:
            await context.happens(
                CREATE_WORK,
                CreateWorkItem(
                    work_item_id=WorkItemId("diagnostic-work"),
                    context_id=context_id,
                    goal="Diagnose the failed child",
                    initial_refs=(),
                    origin=WorkItemOrigin.AGENT,
                    message_id=MessageId(f"work-created-{run_id}"),
                    occurred_at=OccurredAt(context.time),
                ),
            )
        if should_fail:
            await context.fails(
                inference,
                RunFailure(
                    category=ErrorCategory.SANDBOX_FAILED,
                    developer=DeveloperDiagnostic(summary=failure_summary),
                    agent_sentence="Diagnostic fixture completed",
                    exit_code=1,
                ),
            )
    if close:
        await context.closes()
    if include_resource:
        await _register_resource(
            context, context_resources_root(store_root, context_id)
        )
    await context.close()
    return path


async def _register_resource(context: LivedContext, content_root: Path) -> None:
    digest = sha256(b"abc").hexdigest()
    locator = f"sha256/{digest[:2]}/{digest}"
    content = content_root / locator
    content.parent.mkdir(parents=True, exist_ok=True)
    content.write_bytes(b"abc")
    await context.store.run(
        context_resource_commands(lambda _context, record: record.digest == digest),
        register_resource_command_name(ResourceScope.CONTEXT),
        RegisterResource(
            record=ResourceRecord(
                resource_id=ResourceId("resource-1"),
                digest=ResourceDigest(digest),
                size=ByteCount(3),
                media_type=MediaType("text/plain"),
                locator=ResourceStoreLocator(locator),
            ),
            message_id=MessageId("resource-registered"),
            occurred_at=OccurredAt(context.time),
        ),
        command_id="resource",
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


def _resource_is_valid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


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
                instructions=f"Diagnose {context_id}",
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
    occurred_at = 1.0
    async with running_instance(path) as actor:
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

    def _store(
        context_id: str,
        run_id: str,
        parent_id: str | None,
        layer: AgentRole,
        *,
        fail_runs: bool = False,
        close: bool = False,
        include_work: bool = False,
    ) -> None:
        seed_message_log(
            store_root,
            context_id=context_id,
            run_id=run_id,
            parent_context_id=parent_id,
            layer=layer,
            provisioning_message_id=MessageId(f"provision-{context_id}"),
            fail_runs=fail_runs,
            close=close,
            include_work=include_work,
            failure_summary=failure_summary,
        )

    _store(root, "root-run", personal, AgentRole.WORKSPACE)
    _store(
        failed_child,
        failed_run_id,
        root,
        AgentRole.CHILD,
        fail_runs=True,
        include_work=True,
    )
    _store(
        grandchild,
        grandchild_run_id,
        failed_child,
        AgentRole.CHILD,
    )
    _store(
        closed_child,
        "closed-run",
        root,
        AgentRole.CHILD,
        close=True,
    )
    _store(
        corrupt_child,
        "corrupt-run",
        root,
        AgentRole.CHILD,
    )
    _store(
        sibling,
        "sibling-run",
        personal,
        AgentRole.WORKSPACE,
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
        failure_message_id=f"{failed_run_id}:failed",
    )
