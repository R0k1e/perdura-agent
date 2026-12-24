"""Owned resource metadata stays readable; content reads verify actual bytes."""

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.long_context_reads import call_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from perdura.abi.notice.message import revalidate_closed_frozen_model
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.resource.errors import ResourceCorrupt, ResourceNotRegistered
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import ValidationError

pytestmark = pytest.mark.contract_family("runtime.execution")


async def _context(opened: NativeExternalRuns, key: str) -> ContextId:
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": key},
        json={
            "instructions": "Keep resource integrity",
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "sandbox": "workspace-write",
            },
        },
    )
    assert response.status_code == 200, response.text
    return ContextId(response.json()["context_id"])


async def _register(opened: NativeExternalRuns, root: Path, owner: ContextId):
    service = ContextResourceServices(root, opened.contexts, actor_test_deadline)(owner)
    async with opened.coordinator.hold():
        resource_id = await service.register(
            idempotency_key=IdempotencyKey(f"{owner}:resource"),
            data=b"shown",
            media_type=MediaType("text/plain"),
            occurred_at=OccurredAt(7),
        )
    return service, resource_id


async def test_owned_resource_reads_preserve_metadata_and_content_without_state_changes(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner = await _context(opened, "owned-resource")
        service, resource_id = await _register(opened, tmp_path, owner)
        before = await opened.contexts.snapshot(owner)

        record = await opened.reads.resource(call_context(), owner, resource_id)

        assert record == before.resources.require(resource_id)
        assert await service.read(resource_id) == b"shown"
        assert await opened.contexts.snapshot(owner) == before


async def test_another_context_cannot_read_unregistered_bytes_even_if_they_exist(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner = await _context(opened, "resource-owner")
        other = await _context(opened, "resource-other")
        _service, resource_id = await _register(opened, tmp_path, owner)
        other_store = ContentAddressedResourceStore(
            context_resources_root(tmp_path, other)
        )
        copied = other_store.put(b"shown")
        record = (await opened.contexts.snapshot(owner)).resources.require(resource_id)
        assert copied.digest == record.digest
        before = await opened.contexts.snapshot(other)

        with pytest.raises(ResourceNotRegistered):
            await opened.reads.resource(call_context(), other, resource_id)

        assert await opened.contexts.snapshot(other) == before
        assert await opened.reads.resource(call_context(), owner, resource_id) == record


async def test_tampered_bytes_are_refused_by_content_while_owned_metadata_is_readable(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        owner = await _context(opened, "corrupt-resource")
        service, resource_id = await _register(opened, tmp_path, owner)
        state = await opened.contexts.snapshot(owner)
        record = state.resources.require(resource_id)
        store = ContentAddressedResourceStore(context_resources_root(tmp_path, owner))
        store.resolve_content_path(record.locator).write_bytes(b"tampered")

        with pytest.raises(ResourceCorrupt):
            await service.resolve_record(resource_id)
        with pytest.raises(ResourceCorrupt):
            await service.read(resource_id)

        assert await opened.reads.resource(call_context(), owner, resource_id) == record
        assert await opened.contexts.snapshot(owner) == state


def test_a_closed_metadata_record_is_not_a_valid_complete_context_state() -> None:
    metadata = ContextRecord(
        context_id=ContextId("resource-owner"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Owned resources",
        instructions="Verify the owning current state",
    )

    with pytest.raises(ValidationError):
        revalidate_closed_frozen_model(
            metadata, model_type=ContextState, location="test.resource-owner"
        )
