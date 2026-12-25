"""Personal memory is readable across workspaces; writes require a source grant."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from anyio import Lock
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from helpers.conversation_rows import code_call, running_code
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.instance_state import build_empty_instance_state
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_records import MemoryRecord
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.context_memory_access import LocalContextMemoryAccess
from perdura.infra.runtime.execution.memory_runtimes import (
    AuthorizedMemoryRuntime,
    SerializedMemoryRuntime,
)
from perdura.kernel.context.configuration_rows import (
    keep_configuration,
    kept_configuration,
)
from perdura.kernel.context.inference_commands import active_inference
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import (
    RESOURCE_GRANT,
    ContextTransaction,
    context_of,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId, MessageId, OperationId

pytestmark = pytest.mark.contract_family("runtime.memory")
ROOT = ContextId("personal")
CHILD = ContextId("research")
PREFERENCE = "preferences/report-format.md"
NOTE = "notes/local.md"


class Snapshots(HeldContexts):
    def __init__(self):
        root = ContextRecord(
            context_id=ROOT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="",
            opened_message_id=MessageId("open-root"),
        )
        child = ContextRecord(
            context_id=CHILD,
            parent_context_id=ROOT,
            layer=AgentRole.WORKSPACE,
            title="Research",
            instructions="",
            opened_message_id=MessageId("open-child"),
        )
        held = HeldContext(child)
        admitted = resolve_context(ContextLineage(nodes=(root, child)))
        submission, claim, run = running_code("write")
        call = code_call("write", "memory.write_entry", {})

        def working(tx: ContextTransaction) -> None:
            """The Inference's code runs and makes the call that uses memory."""

            turn = queued_inference(
                "turn",
                context_id=CHILD,
                configuration_ref=keep_configuration(tx, admitted),
            )
            tx.put(
                turn,
                submission.model_copy(
                    update={"context_id": CHILD, "inference_origin": turn.origin}
                ),
                claim.model_copy(update={"context_id": CHILD}),
                run,
                call.model_copy(update={"context_id": CHILD}),
            )

        held.write(working)
        super().__init__((HeldContext(root), held))

    async def read_resource_grants(
        self, context_id: ContextId
    ) -> tuple[ContextResourceGrant, ...]:
        return self.now_at_once(context_id).record.declarations.resource_grants

    def share(self, access: FileAccess | None) -> None:
        grants = (
            ()
            if access is None
            else (
                ContextResourceGrant(
                    resource=SharedContextResource.MEMORY,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=CHILD,
                    export_id=None,
                    access=access,
                ),
            )
        )

        def change(tx: ContextTransaction) -> None:
            tx.delete(*tx.all(RESOURCE_GRANT))
            tx.put(
                tx.context.model_copy(update={"revision": tx.context.revision + 1}),
                *grants,
            )

        self.at(ROOT).write(change)


class Materializer:
    def __init__(self):
        self.prepared: list[ResolvedContext] = []

    async def ensure(self, configuration: ResolvedContext) -> None:
        self.prepared.append(configuration)

    def runtime_for(self, configuration: ResolvedContext):
        raise AssertionError("Memory authorization does not select another runtime")


@dataclass
class Sharing:
    snapshots: Snapshots
    access: LocalContextMemoryAccess
    root: AuthorizedMemoryStore
    child: AuthorizedMemoryStore
    shared: AuthorizedMemoryRuntime
    local: AuthorizedMemoryRuntime


def _reader(context: HeldContext) -> NativeMemoryCaller:
    """The call of the Context's running code, as a reader of a memory."""

    def question(rows: ContextRows) -> NativeMemoryCaller:
        inference = active_inference(rows)
        assert inference is not None
        return NativeMemoryCaller(
            context_id=context_of(rows).context_id,
            configuration=kept_configuration(rows, inference.configuration_ref),
            permission_goal_epoch=context_of(rows).permission_goal_epoch,
            security=inference.request_flags,
            inference=inference,
            operation_id=OperationId("call-write"),
            claim_id=MessageId("claim-write"),
        )

    return context.ask(question)


@pytest.fixture
async def sharing(tmp_path: Path) -> AsyncIterator[Sharing]:
    snapshots = Snapshots()
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        snapshots,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    directories = ContextDirectories(instance_root=tmp_path, directory=ContextDirectory)
    access = LocalContextMemoryAccess(
        snapshots, build_empty_instance_state, queries, coordinator, directories
    )
    root = AuthorizedMemoryStore(
        directories.memory(ROOT),
        context_id=ROOT,
        implementations=builtin_implementations("llm-wiki"),
    )
    child = AuthorizedMemoryStore(
        directories.memory(CHILD),
        context_id=CHILD,
        implementations=builtin_implementations("llm-wiki"),
    )
    await root.initialize()
    await child.initialize()
    await root.upsert(
        MemoryRecord(
            path=PREFERENCE,
            type="insight",
            title="Report format",
            content="One page PDF with summary table first",
            description="Report preference",
        )
    )
    await child.upsert(
        MemoryRecord(
            path=NOTE,
            type="insight",
            title="Local note",
            content="Research draft location",
            description="Local research",
        )
    )
    reader = _reader(snapshots.at(CHILD))
    root_resource = access.bind_resource(ROOT, root.root)
    child_resource = access.bind_resource(CHILD, child.root)
    try:
        yield Sharing(
            snapshots,
            access,
            root,
            child,
            AuthorizedMemoryRuntime(
                SerializedMemoryRuntime(root, ROOT, Lock()),
                ROOT,
                reader,
                access,
                root_resource,
            ),
            AuthorizedMemoryRuntime(
                SerializedMemoryRuntime(child, CHILD, Lock()),
                CHILD,
                reader,
                access,
                child_resource,
            ),
        )
    finally:
        await root.shutdown()
        await child.shutdown()
        root_resource.close()
        child_resource.close()


async def test_personal_memory_is_readable_without_an_explicit_source_grant(
    sharing: Sharing,
) -> None:
    assert (await sharing.shared.get(PREFERENCE)).path == PREFERENCE
    assert (await sharing.local.get(NOTE)).path == NOTE


async def test_read_only_grant_shares_the_exact_store_and_agent_index(
    sharing: Sharing,
) -> None:
    sharing.snapshots.share(FileAccess.READ_ONLY)
    assert (await sharing.shared.get(PREFERENCE)).content == (
        await sharing.root.get(PREFERENCE)
    ).content
    assert (
        await sharing.shared.build_context_snapshot()
        == await sharing.root.build_context_snapshot()
    )
    with pytest.raises(ContextAccessDenied):
        await sharing.shared.upsert(
            MemoryRecord(
                path=NOTE, type="insight", title="Forbidden", content="Forbidden"
            )
        )
    with pytest.raises(LookupError):
        await sharing.local.get(PREFERENCE)


async def test_granted_write_reaches_the_same_source_store_and_revocation_is_live(
    sharing: Sharing,
) -> None:
    sharing.snapshots.share(FileAccess.READ_WRITE)
    original = await sharing.shared.get(PREFERENCE)
    await sharing.shared.upsert(original.model_copy(update={"content": "Two pages"}))
    assert (await sharing.root.get(PREFERENCE)).content == "Two pages"
    sharing.snapshots.share(None)
    assert (await sharing.shared.get(PREFERENCE)).path == PREFERENCE
    with pytest.raises(ContextAccessDenied):
        await sharing.shared.delete(PREFERENCE)
    assert (await sharing.root.get(PREFERENCE)).content == "Two pages"
    assert (await sharing.local.get(NOTE)).content == "Research draft location"


async def test_searches_stay_with_the_explicit_owner_after_write_grant_revocation(
    sharing: Sharing,
) -> None:
    sharing.snapshots.share(FileAccess.READ_ONLY)
    shared_hits = await sharing.shared.search("Report", limit=10)
    assert any(hit.record.path == PREFERENCE for hit in shared_hits)
    assert await sharing.local.search("Report", limit=10) == []
    sharing.snapshots.share(None)
    assert await sharing.shared.search("Report", limit=10) == shared_hits


async def test_closed_sibling_source_refuses_retained_grant_without_closing_reader(
    sharing: Sharing, tmp_path: Path
) -> None:
    source_id = ContextId("shared-sibling")
    sharing.snapshots.share(FileAccess.READ_ONLY)
    source_record = sharing.snapshots.now_at_once(ROOT).record.model_copy(
        update={"context_id": source_id, "parent_context_id": ROOT}
    )
    sharing.snapshots.add(HeldContext(source_record))
    source = AuthorizedMemoryStore(
        sharing.access.directories.memory(source_id),
        context_id=source_id,
        implementations=builtin_implementations("llm-wiki"),
    )
    await source.initialize()
    try:
        record = await sharing.root.get(PREFERENCE)
        await source.upsert(record)
        resource = sharing.access.bind_resource(source_id, source.root)
        borrowed = AuthorizedMemoryRuntime(
            SerializedMemoryRuntime(source, source_id, Lock()),
            source_id,
            _reader(sharing.snapshots.at(CHILD)),
            sharing.access,
            resource,
        )
        assert (await borrowed.get(PREFERENCE)).content == record.content
        sharing.snapshots.at(source_id).write(
            lambda tx: tx.put(
                tx.context.model_copy(
                    update={
                        "lifecycle": ContextLifecycle.CLOSED,
                        "revision": tx.context.revision + 1,
                    }
                )
            )
        )
        with pytest.raises(ContextAccessDenied):
            await borrowed.get(PREFERENCE)
        assert (await sharing.local.get(NOTE)).path == NOTE
        assert (await source.get(PREFERENCE)).content == record.content
    finally:
        await source.shutdown()
        resource.close()
