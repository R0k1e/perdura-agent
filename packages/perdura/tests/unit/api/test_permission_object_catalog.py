"""Known object selection uses canonical rule and answerable request identities."""

from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.conversation_rows import channel_rows
from helpers.plugin_removal import held_context
from helpers.settings_rows import SettingsRows
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.api.http.dashboard.context_settings import router
from perdura.api.http.deps import get_application_services
from perdura.app.application_boundary import ContextAccessDenied
from perdura.app.context_settings_use_cases import (
    ContextSettingsRuntime,
    ContextSettingsUseCases,
)
from perdura.app.settings_use_cases import SettingsConfig, SettingsUseCases
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.now import context_now
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ChannelId, ContextId

CONTEXT_ID = ContextId("context-1")
pytestmark = pytest.mark.anyio


class _OperatorRows(SettingsRows):
    """Reads that serve the operator alone."""

    async def read(self, call, context_id, question):
        if call.principal_id != "operator":
            raise ContextAccessDenied("A real operator is required")
        return await super().read(call, context_id, question)


def _boundary(*, answered=False, principal="operator"):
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
    # An answered card is no longer pending.
    card = SimpleNamespace(
        content=InteractionRequestContent.model_construct(
            request=ApprovalRequest.model_construct(permissions=permissions)
        )
    )
    personal = held_context(ContextId("parent"))
    state = held_context(CONTEXT_ID, parent_context_id=personal.context_id)
    opened = channel_rows(ChannelId("opened"))
    state.write(lambda tx: tx.put(*opened))
    service = ContextSettingsUseCases(
        cast(
            "ContextSettingsRuntime",
            _OperatorRows(personal, state, pending=() if answered else (card,)),
        ),
        cast("SettingsConfig", None),
        settings=cast("SettingsUseCases", None),
        approval_grants=HostApprovalGrants(),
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


async def test_catalog_offers_only_objects_a_rule_can_decide():
    app, state, host, task = _boundary()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.context_id}/permissions/objects"
        )
    assert response.status_code == 200
    body = response.json()
    assert body["context_id"] == str(state.context_id)
    assert body["revision"] == state.ask(context_now).record.revision
    objects = body["objects"]
    assert host.model_dump(mode="json") not in objects
    assert task.model_dump(mode="json") not in objects
    assert {"kind": "all", "instance_id": str(LOCAL_INSTANCE_ID)} in objects
    assert {
        "kind": "context",
        "instance_id": str(LOCAL_INSTANCE_ID),
        "context_id": str(state.context_id),
    } in objects
    assert any(object["kind"] == "channel" for object in objects)
    assert not {object["kind"] for object in objects} & _DECIDED_ELSEWHERE


async def test_catalog_keeps_recorded_rule_targets_after_the_request_is_answered(
    tmp_path, monkeypatch
):
    app, state, host, task = _boundary(answered=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.context_id}/permissions/objects"
        )
    assert response.status_code == 200
    objects = response.json()["objects"]
    assert host.model_dump(mode="json") not in objects
    assert task.model_dump(mode="json") not in objects
    assert state.ask(context_now).record.declarations.permissions.rules == ()
    assert any(item["kind"] == "context" for item in objects)


async def test_catalog_refuses_a_nonoperator():
    app, state, _, _ = _boundary(principal="agent")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://catalog.test"
    ) as client:
        response = await client.get(
            f"/ui-api/v1/contexts/{state.context_id}/permissions/objects"
        )
    assert response.status_code == 403
