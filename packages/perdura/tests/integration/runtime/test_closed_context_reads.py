"""Closed Context history and current metadata remain read-only and exact."""

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OperationId,
    RequestId,
    RuntimeComponentId,
)

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


def operator() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("retained-read"),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


async def close_context(
    opened: NativeExternalRuns, owner: ContextId, *, revisions: int
) -> ContextState:
    parent = opened.instance.state.contexts.personal_context_id
    if parent is None:
        raise ValueError("Actual Instance must have its personal Context")
    await opened.provisioning.create(
        ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"create:{owner}"),
            title=f"{owner} requested",
            instructions="Original goal",
            initial_declarations=ContextDeclarations(),
            initial_responsible=responsible_descriptor(owner),
            parent_endpoint=responsible_descriptor(parent),
        )
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test.retained-context"),
    )
    for index in range(revisions):
        state = await opened.contexts.snapshot(owner)
        command_id = CommandId(f"{owner}:metadata:{index}")
        await opened.commands.submit(
            owner,
            Command(
                command_id=command_id,
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=owner,
                    expected_revision=state.record.revision,
                    title=f"{owner} renamed {index}",
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=opened.instance.command_time(),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
    state = await opened.contexts.snapshot(owner)
    if state.runs:
        raise ValueError("This read traversal does not simulate Run settlement")
    closing = (
        await ContextLifecycleUseCases(
            opened.bootstrap.runtime, wait_timeout_seconds=1
        ).request_close(
            MutationCallContext(
                call=operator(), idempotency_key=IdempotencyKey(f"close:{owner}")
            ),
            owner,
            state.record.revision,
        )
    ).unwrap()
    await ContextCloseCompletion(
        contexts=opened.contexts,
        directory=lambda: opened.instance.state.contexts,
        commands=opened.commands,
        coordinator=opened.coordinator,
        deadline=lambda: create_local_deadline(5),
        clock=opened.instance.command_time,
        begin_settlement=_no_run_settlement,
        closed=_no_run_settlement,
    ).finalize(owner, closing.revision)
    closed = await opened.contexts.snapshot(owner)
    assert closed.record.lifecycle is ContextLifecycle.CLOSED
    return closed


async def _no_run_settlement(_owner: ContextId) -> None:
    return None


async def read_one_page(opened: NativeExternalRuns, owner: ContextId) -> None:
    page = await opened.contexts.read_after(owner, LogPosition(0), limit=1)
    assert len(page) == 1
    position, _, message = page[0]
    assert (
        await opened.contexts.read_by_name(
            owner, message.meta.name, after=LogPosition(0), limit=1
        )
        == page
    )
    assert await opened.contexts.get_message(owner, message.meta.id) == page[0]
    raw = await opened.contexts.read_history(owner, after=LogPosition(0), limit=1)
    assert len(raw.records) == 1
    assert raw.records[0].message_id == message.meta.id
    next_page = await opened.contexts.read_after(owner, position, limit=1)
    assert len(next_page) == 1
    assert next_page[0][0] > position


@pytest.mark.anyio
async def test_closed_history_pages_keep_exact_owner_and_cursor_without_writes(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owners = (ContextId("short-history"), ContextId("long-history"))
        retained = [
            await close_context(opened, owner, revisions=count)
            for owner, count in zip(owners, (1, 4), strict=True)
        ]
        assert retained[1].log_position > retained[0].log_position
        for owner, before in zip(owners, retained, strict=True):
            await read_one_page(opened, owner)
            assert await opened.contexts.snapshot(owner) == before
            assert before.record.lifecycle is ContextLifecycle.CLOSED
            assert before.runs == ()


@pytest.mark.anyio
async def test_interleaved_closed_context_reads_preserve_every_owner_without_starting_runs(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owners = tuple(ContextId(f"retained-{index}") for index in range(3))
        states = {
            owner: await close_context(opened, owner, revisions=1) for owner in owners
        }
        for owner in (*states, *reversed(states)):
            await read_one_page(opened, owner)
        assert {
            owner: await opened.contexts.snapshot(owner) for owner in states
        } == states
        assert all(state.runs == () for state in states.values())


@pytest.mark.anyio
async def test_directory_reads_current_closed_metadata_after_restart_without_domain_writes(
    tmp_path: Path,
) -> None:
    owners = (ContextId("directory-first"), ContextId("directory-second"))
    async with native_external_runs(tmp_path) as opened:
        retained = {
            owner: await close_context(opened, owner, revisions=2) for owner in owners
        }
    async with native_external_runs(tmp_path, recover=True) as reopened:
        queries = ContextDashboardQueries(
            reopened.reads,
            clock=reopened.instance.command_time,
            result_queries=ContextResultQueries(
                reopened.reads, clock=reopened.instance.command_time
            ),
        )
        before = {owner: await reopened.contexts.snapshot(owner) for owner in owners}
        first = await queries.directory(operator())
        second = await queries.directory(operator())
        assert first == second
        indexed = {item.context_id: item for item in first.items}
        for owner in owners:
            assert indexed[owner].title == retained[owner].record.title
            assert indexed[owner].instructions == retained[owner].record.instructions
            assert indexed[owner].lifecycle is ContextLifecycle.CLOSED
            assert indexed[owner].latest_inference is None
        assert (
            {owner: await reopened.contexts.snapshot(owner) for owner in owners}
            == before
            == retained
        )
