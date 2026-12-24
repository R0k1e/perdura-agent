"""A Context's rows answer whether its owner is open, closed or failed."""

import sqlite3
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import SETTINGS, ContextTransaction
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId

_PROVISIONED = MessageId("provisioned")


def _no_owner(_rows: RowReader) -> None:
    """Whoever opens an owner checks its packages, and these reads open none."""

    raise AssertionError("A read opened an owner")


def _entry(
    context_id: ContextId, parent: ContextId | None = None
) -> ContextDirectoryEntry:
    return ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"created-{context_id}"),
            instructions="",
            initial_responsible=responsible_descriptor(context_id),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None if parent is None else responsible_descriptor(parent),
        ),
        provisioning_message_id=MessageId(f"{_PROVISIONED}-{context_id}"),
        phase=ContextProvisioningPhase.READY,
        opened_message_id=MessageId("opened"),
    )


async def _context(root: Path) -> tuple[ContextStore, ContextSupervisor]:
    """A Context's store with its writer, and a supervisor that opened nothing."""

    path = context_store_path(root, CONTEXT)
    path.parent.mkdir(parents=True)
    store = await open_context_store(path)
    entry = _entry(CONTEXT)
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"provisioning_message_id": entry.provisioning_message_id}
            )
        )
    )
    supervisor = ContextSupervisor(
        instance_root=root,
        activity=LogAdvanceHub(location="test activity"),
        directory=lambda: ContextDirectory(
            personal_context_id=CONTEXT,
            entries=(entry, _entry(ContextId("lost"), CONTEXT)),
        ),
        artifacts=ContextActorArtifacts(
            commands={},
            message_definitions=context_message_registry(),
            require_packages=_no_owner,
        ),
        clock=lambda: OccurredAt(1.0),
        mailbox_capacity=1,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
        diagnostics=BindableRuntimeDiagnosticSink(),
    )
    return store, supervisor


def _titled(title: str):
    def write(tx: ContextTransaction) -> None:
        tx.put(tx.context.model_copy(update={"title": title}))

    return write


def _title(rows: ContextRows) -> str | None:
    return rows.context.title


async def test_a_read_sees_each_commit_and_needs_no_open_owner(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    before = await contexts.now(CONTEXT)
    seen_inside: list[str | None] = []

    def rename(tx: ContextTransaction) -> None:
        _titled("Garden")(tx)
        # Another reader meets the open transaction: no wait, nothing of it.
        seen_inside.append(read_context_rows(store.log.path, CONTEXT, _title))

    await store.step(rename)
    now = await contexts.now(CONTEXT)
    assert seen_inside == [None]
    assert now.record.title == "Garden"
    assert now.position > before.position

    await store.log.close()
    assert await contexts.now(CONTEXT) == now


async def test_a_refusal_of_the_question_is_the_answer(tmp_path) -> None:
    store, contexts = await _context(tmp_path)

    def refuse(rows: ContextRows) -> None:
        raise ContextCommandRefused("not for you")

    with pytest.raises(ContextCommandRefused, match="not for you"):
        await contexts.read(CONTEXT, refuse)
    await store.log.close()


async def test_an_unreadable_store_fails_its_reader_alone(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    await store.step(lambda tx: tx.put(ExecutionSettings()))

    with pytest.raises(ContextRuntimeUnavailableError) as absent:
        await contexts.read(ContextId("lost"), _title)
    assert absent.value.failure is ContextOwnerFailure.STORE_FAILED

    with sqlite3.connect(store.log.path) as connection:
        connection.execute("UPDATE object SET body = '{}' WHERE kind = 'settings'")
    connection.close()
    with pytest.raises(ContextRuntimeUnavailableError) as damaged:
        await contexts.read(CONTEXT, lambda rows: rows.get(SETTINGS, "singleton"))
    assert damaged.value.failure is ContextOwnerFailure.RECORDS_INVALID
    assert damaged.value.context_id == CONTEXT

    # What does not touch the damaged row still reads.
    assert await contexts.read(CONTEXT, _title) is None
    await store.log.close()
