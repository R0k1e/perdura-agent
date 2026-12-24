"""Known object selection uses canonical rule and answerable request identities."""

from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.config_service import build_test_config_service
from helpers.context_execution import read_responsible
from helpers.context_plugin_services import _harness
from helpers.declared_waker_fixtures import CONTEXT_ID
from helpers.native_approval_contracts import resolve_native_approval
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.interaction_protocol import ApprovalDecision
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.dashboard.context_settings import router
from perdura.api.http.deps import get_application_services
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, OperationId

pytestmark = pytest.mark.anyio


def _boundary(tmp_path, monkeypatch, *, answered=False, principal="operator"):
    host = FilesystemPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path="/reports",
        extent="directory",
    )
    # Identical paths in distinct realms are distinct canonical objects.
    task = FilesystemPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.TASK,
        owner_context_id=CONTEXT_ID,
        path="/reports",
        extent="directory",
    )
    permissions = (
        PermissionRequest(
            requirements=tuple(
                PermissionRequirement(object=object, level=PermissionLevel.READ)
                for object in (host, host, task)
            ),
            reason="Read the reports",
        ),
    )
    approval = resolve_native_approval(ApprovalDecision.APPROVE, permissions)
    state = approval.after if answered else approval.before
    _, runtime, backend, _ = _harness(tmp_path)
    personal = runtime.states[ContextId("parent")]
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "parent_context_id": personal.record.context_id,
                    "layer": AgentRole.WORKSPACE,
                }
            )
        }
    )
    runtime.states[state.record.context_id] = state
    directory = ContextDirectory(
        personal_context_id=personal.record.context_id,
        entries=tuple(
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=owner.record.context_id,
                    parent_context_id=owner.record.parent_context_id,
                    layer=owner.record.layer,
                    operation_id=OperationId(f"catalog-{owner.record.context_id}"),
                    instructions=owner.record.instructions,
                    initial_responsible=read_responsible(owner),
                    initial_declarations=owner.record.declarations,
                    parent_endpoint=None
                    if owner.record.parent_context_id is None
                    else read_responsible(personal),
                ),
                provisioning_message_id=owner.record.opened_message_id,
                opened_message_id=owner.record.opened_message_id,
                phase=ContextProvisioningPhase.READY,
            )
            for owner in (personal, state)
        ),
    )

    async def snapshot_directory(call):
        await runtime.snapshot(call, state.record.context_id)
        return directory

    # Reuse the production answerability path over the genuinely posted request.
    reads = LocalOperatorContextReads(
        instance=MagicMock(),
        contexts=MagicMock(),
        configurations=MagicMock(),
        bindings=MagicMock(),
    )
    monkeypatch.setattr(
        runtime, "pending_requests", reads.pending_requests, raising=False
    )
    monkeypatch.setattr(
        runtime, "snapshot_directory", snapshot_directory, raising=False
    )
    config = build_test_config_service(
        tmp_path, secret_backend=backend, instance_state=lambda: runtime.state
    )
    service = ContextSettingsUseCases(
        runtime, config, settings=SettingsUseCases(backend, config)
    )

    class Services:
        context_settings = service

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = principal
        request.state.capabilities = frozenset()
        request.state.request_id = "object-catalog"
        return await call_next(request)

    return app, state, host, task


# The sandbox mode and always-allow decide these; no rule does.
_DECIDED_ELSEWHERE = {
    "filesystem",
    "network_endpoint",
    "plugin_binding",
    "execution_environment",
}


async def test_catalog_offers_only_objects_a_rule_can_decide(tmp_path, monkeypatch):
    app, state, host, task = _boundary(tmp_path, monkeypatch)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.record.context_id}/permissions/objects"
        )
    assert response.status_code == 200
    body = response.json()
    assert body["context_id"] == str(state.record.context_id)
    assert body["revision"] == state.record.revision
    objects = body["objects"]
    assert host.model_dump(mode="json") not in objects
    assert task.model_dump(mode="json") not in objects
    assert {"kind": "all", "instance_id": str(LOCAL_INSTANCE_ID)} in objects
    assert {
        "kind": "context",
        "instance_id": str(LOCAL_INSTANCE_ID),
        "context_id": str(state.record.context_id),
    } in objects
    assert any(object["kind"] == "channel" for object in objects)
    assert not {object["kind"] for object in objects} & _DECIDED_ELSEWHERE


async def test_catalog_keeps_recorded_rule_targets_after_the_request_is_answered(
    tmp_path, monkeypatch
):
    app, state, host, task = _boundary(tmp_path, monkeypatch, answered=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.record.context_id}/permissions/objects"
        )
    assert response.status_code == 200
    objects = response.json()["objects"]
    assert host.model_dump(mode="json") not in objects
    assert task.model_dump(mode="json") not in objects
    assert state.record.declarations.permissions.rules == ()
    assert any(item["kind"] == "context" for item in objects)


async def test_catalog_refuses_a_nonoperator(tmp_path, monkeypatch):
    app, state, _, _ = _boundary(tmp_path, monkeypatch, principal="agent")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.record.context_id}/permissions/objects"
        )
    assert response.status_code == 403
