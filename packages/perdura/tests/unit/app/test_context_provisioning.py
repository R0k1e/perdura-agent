"""Recoverable Context creation resumes committed intent without name matching."""

from __future__ import annotations

import anyio
import pytest
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from perdura.abi.context import ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefusalReason,
    ContextLifecycleRefused,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import ContextId, MessageId, OperationId


class ProvisionPort:
    def __init__(self) -> None:
        self.current = ContextDirectory()
        self.creation_count = 0
        self.authorization_count = 0
        self.fail_open = False
        self.denied = False
        self.lifecycles: dict[ContextId, ContextLifecycle] = {}

    async def record(self, context_id: ContextId) -> ContextRecord:
        entry = next(
            item
            for item in self.current.entries
            if item.intent.context_id == context_id
        )
        return ContextRecord(
            context_id=context_id,
            parent_context_id=entry.intent.parent_context_id,
            layer=entry.intent.layer,
            title=entry.intent.title,
            instructions=entry.intent.instructions,
            lifecycle=self.lifecycles.get(context_id, ContextLifecycle.OPEN),
        )

    async def directory(self) -> ContextDirectory:
        snapshot = self.current
        await anyio.lowlevel.checkpoint()
        return snapshot

    async def authorize_provision(self, parent_context_id: ContextId | None) -> None:
        self.authorization_count += 1
        if self.denied:
            raise PermissionError("Provisioning denied")

    async def commit_intent(
        self, intent: ContextProvisioningIntent
    ) -> ContextDirectoryEntry:
        before = self.current
        self.current = admit_context_intent(
            self.current, intent, MessageId("intent-" + intent.context_id)
        )
        if self.current != before:
            self.creation_count += 1
        return next(
            entry
            for entry in self.current.entries
            if entry.intent.context_id == intent.context_id
        )

    async def ensure_context(self, entry: ContextDirectoryEntry) -> MessageId:
        if self.fail_open:
            raise OSError("Store temporarily unavailable")
        return MessageId("opened-" + entry.intent.context_id)

    async def acknowledge(
        self, entry: ContextDirectoryEntry, opened_message_id: MessageId
    ) -> ContextDirectoryEntry:
        self.current = acknowledge_context_ready(
            self.current,
            entry.intent.context_id,
            entry.provisioning_message_id,
            opened_message_id,
        )
        return next(
            candidate
            for candidate in self.current.entries
            if candidate.intent.context_id == entry.intent.context_id
        )


def intent() -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(ContextId("personal")),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None,
        context_id=ContextId("personal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=OperationId("root-op"),
        title="Personal",
        instructions="Coordinate",
    )


@pytest.mark.anyio
async def test_failed_store_open_keeps_intent_and_retry_resumes_same_identity() -> None:
    port = ProvisionPort()
    service = ContextProvisioningService(
        port, coordinator=ContextAdmissionCoordinator()
    )
    port.fail_open = True
    with pytest.raises(OSError):
        await service.create(intent())
    assert port.creation_count == 1
    assert port.current.entries[0].phase is ContextProvisioningPhase.INTENT
    port.fail_open = False
    port.denied = True
    ready = await service.create(intent())
    assert ready.intent.context_id == intent().context_id
    assert ready.phase is ContextProvisioningPhase.READY
    assert port.creation_count == 1
    assert port.authorization_count == 1


@pytest.mark.anyio
async def test_concurrent_retries_return_one_created_context() -> None:
    port = ProvisionPort()
    coordinator = ContextAdmissionCoordinator()
    services = (
        ContextProvisioningService(port, coordinator=coordinator),
        ContextProvisioningService(port, coordinator=coordinator),
    )
    results: list[ContextDirectoryEntry] = []

    async def create(index: int) -> None:
        results.append(await services[index % len(services)].create(intent()))

    async with anyio.create_task_group() as group:
        for _index in range(5):
            group.start_soon(create, _index)
    assert len(results) == 5
    assert all(entry == results[0] for entry in results)
    assert port.creation_count == 1
    assert port.authorization_count == 1


@pytest.mark.anyio
async def test_reused_operation_with_changed_inputs_cannot_change_goal() -> None:
    port = ProvisionPort()
    service = ContextProvisioningService(
        port, coordinator=ContextAdmissionCoordinator()
    )
    await service.create(intent())
    with pytest.raises(ValueError):
        await service.create(
            intent().model_copy(update={"instructions": "Another goal"})
        )
    assert port.current.entries[0].intent.instructions == "Coordinate"


@pytest.mark.anyio
async def test_denied_new_creation_does_not_commit_an_intent() -> None:
    port = ProvisionPort()
    port.denied = True
    with pytest.raises(PermissionError):
        await ContextProvisioningService(
            port, coordinator=ContextAdmissionCoordinator()
        ).create(intent())
    assert port.current.entries == ()
    assert port.creation_count == 0


@pytest.mark.anyio
async def test_same_operation_text_from_distinct_context_callers_creates_distinct_children() -> (
    None
):
    port = ProvisionPort()
    service = ContextProvisioningService(
        port, coordinator=ContextAdmissionCoordinator()
    )
    await service.create(intent())
    root_id = ContextId("personal")
    first_id, second_id = ContextId("child-a"), ContextId("child-b")
    common = {
        "parent_context_id": root_id,
        "layer": AgentRole.WORKSPACE,
        "parent_endpoint": responsible_descriptor(root_id),
        "operation_id": OperationId("same-opaque-operation"),
        "source_run_id": "same-opaque-run",
        "initial_declarations": ContextDeclarations(),
        "title": "Child",
        "instructions": "Coordinate",
    }
    first = ContextProvisioningIntent.model_validate(
        {
            **common,
            "context_id": first_id,
            "source_context_id": root_id,
            "initial_responsible": responsible_descriptor(first_id),
        }
    )
    second = ContextProvisioningIntent.model_validate(
        {
            **common,
            "context_id": second_id,
            "source_context_id": first_id,
            "initial_responsible": responsible_descriptor(second_id),
        }
    )
    await service.create(first)
    await service.create(second)
    assert (await service.create(first)).intent == first
    assert (await service.create(second)).intent == second
    assert port.creation_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("parent", (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED))
async def test_a_child_is_never_provisioned_under_a_parent_that_is_not_open(
    parent: ContextLifecycle,
) -> None:
    port = ProvisionPort()
    service = ContextProvisioningService(
        port, coordinator=ContextAdmissionCoordinator()
    )
    await service.create(intent())
    root_id = ContextId("personal")
    port.lifecycles[root_id] = parent
    before = port.current
    child = ContextProvisioningIntent(
        context_id=ContextId("child"),
        parent_context_id=root_id,
        layer=AgentRole.PERSONAL if root_id is None else AgentRole.WORKSPACE,
        parent_endpoint=responsible_descriptor(root_id),
        initial_responsible=responsible_descriptor(ContextId("child")),
        initial_declarations=ContextDeclarations(),
        operation_id=OperationId("child-op"),
        title="Child",
        instructions="Coordinate",
    )
    with pytest.raises(ContextLifecycleRefused) as refused:
        await service.create(child)
    assert refused.value.reason is ContextLifecycleRefusalReason.CONTEXT_NOT_OPEN
    assert (refused.value.context_id, refused.value.lifecycle) == (root_id, parent)
    assert port.current == before


def test_records_written_with_a_goal_read_as_their_instructions() -> None:
    """Stores written while a Context had a goal open with that text as instructions."""

    recorded_intent = intent().model_dump(mode="json")
    recorded_intent["goal"] = recorded_intent.pop("instructions")
    recorded_intent["goal_signature"] = {
        "arguments": None,
        "arguments_excerpt": None,
        "creator": {"context_id": "parent", "operation_id": "op-1"},
        "inputs": [],
        "return_contract": None,
        "return_contract_excerpt": "int",
    }
    assert ContextProvisioningIntent.model_validate(recorded_intent) == intent()

    record = ContextRecord(
        context_id=ContextId("personal"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal",
        instructions="Coordinate",
    )
    recorded = record.model_dump(mode="json")
    recorded["goal"] = recorded.pop("instructions")
    recorded["goal_signature"] = recorded_intent["goal_signature"]
    recorded["goal_outcome"] = {
        "kind": "returned",
        "message_id": "returned",
        "occurred_at": 3.0,
        "execution_id": "run",
        "step_id": "step",
        "value": {"answer": 4},
    }
    assert ContextRecord.model_validate(recorded) == record
