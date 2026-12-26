"""Native permission authoring reaches canonical Context policy and its resolver."""

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _harness
from helpers.workspace_folders import workspace_folder_policy
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
)
from perdura.api.http.dashboard.context_settings import router
from perdura.api.http.dashboard.contexts import router as contexts_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_lifecycle import router as public_context_router
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId


def _boundary(tmp_path, *, principal="operator"):
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    config = build_test_config_service(
        tmp_path, secret_backend=backend, instance_state=lambda: runtime.state
    )
    settings = SettingsUseCases(backend, config)

    class Services:
        contexts = ContextUseCases(
            MagicMock(spec=ContextDashboardQueries),
            runtime=runtime,
            provisioning=MagicMock(spec=ContextProvisioningService),
            folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
        )
        context_settings = ContextSettingsUseCases(
            runtime,
            config,
            settings=settings,
        )

    app = FastAPI()
    app.include_router(router)
    app.include_router(contexts_router)
    app.include_router(public_context_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = principal
        request.state.capabilities = frozenset()
        request.state.request_id = "native-permission-authoring"
        return await call_next(request)

    return app, runtime


def _binding_requirement(*, package="email", owner=None, level=PermissionLevel.READ):
    return PermissionRequirement(
        object=PluginBindingPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=ContextId("leaf") if owner is None else owner,
            package_name=package,
        ),
        level=level,
    )


def _draft(requirement):
    return {
        "object": requirement.object.model_dump(mode="json"),
        "level": requirement.level.value,
        "lifetime": "continuing",
    }


def _leaf_lineage(runtime):
    return ContextLineage(
        nodes=(
            runtime.states[ContextId("parent")].record,
            runtime.states[ContextId("leaf")].record,
        )
    )


_COMMAND = ExecutionEnvironmentPermissionObject(
    instance_id=LOCAL_INSTANCE_ID,
    context_id=ContextId("leaf"),
    boundary=ExecutionEnvironmentBoundary.HOST,
    principal_identity="501",
)
_ADDRESS = NetworkEndpointPermissionObject(
    instance_id=LOCAL_INSTANCE_ID,
    namespace=NetworkNamespace.HOST,
    host="api.example.com",
    port=443,
)
_FILE = FilesystemPermissionObject(
    instance_id=LOCAL_INSTANCE_ID,
    namespace=FilesystemNamespace.HOST,
    owner_context_id=None,
    path="/srv/notes.txt",
)
_EVERYTHING = AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("target", "level", "refusal"),
    [
        (_FILE, "none", "allow this: Host path '/srv/notes.txt'. Set the sandbox mode"),
        (_ADDRESS, "none", "host endpoint api.example.com:443. Set the sandbox mode"),
        (
            _binding_requirement().object,
            "read_write",
            "Plugin 'email' in Context leaf. Set",
        ),
        (
            _COMMAND,
            "read_write",
            "host execution as '501' in Context leaf. Set the sandbox",
        ),
        (_EVERYTHING, "read_write", "A rule cannot allow everything."),
    ],
    ids=["file", "address", "plugin", "command", "everything"],
)
async def test_a_rule_that_would_decide_nothing_is_refused_with_what_decides(
    tmp_path, target, level, refusal
):
    app, runtime = _boundary(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf/permissions",
            headers={"Idempotency-Key": "without-effect"},
            json={
                "expected_revision": 0,
                "permissions": {
                    "rules": [
                        {
                            "object": target.model_dump(mode="json"),
                            "level": level,
                            "lifetime": "continuing",
                        }
                    ]
                },
            },
        )
    assert response.status_code == 400, response.text
    assert refusal in response.text
    assert runtime.commands == []


@pytest.mark.anyio
async def test_operator_replaces_an_existing_context_goal_through_metadata(tmp_path):
    app, runtime = _boundary(tmp_path)
    before = runtime.states[ContextId("leaf")].record
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf",
            headers={"Idempotency-Key": "context-goal"},
            json={
                "expected_revision": 0,
                "title": "Leaf",
                "instructions": "Investigate the incident",
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["instructions"] == "Investigate the incident"
    assert response.json()["title"] == "Leaf"
    after = runtime.states[ContextId("leaf")].record
    assert after.instructions == "Investigate the incident"
    assert after.title == "Leaf"
    assert after.revision == before.revision + 1
    assert runtime.commands != []


@pytest.mark.anyio
async def test_a_block_of_everything_is_stored(tmp_path):
    app, runtime = _boundary(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf/permissions",
            headers={"Idempotency-Key": "all-objects"},
            json={
                "expected_revision": 0,
                "permissions": {
                    "rules": [
                        {
                            "object": AllPermissionObjects(
                                instance_id=LOCAL_INSTANCE_ID
                            ).model_dump(mode="json"),
                            "level": "none",
                            "lifetime": "continuing",
                        }
                    ]
                },
            },
        )
    assert response.status_code == 200, response.text
    leaf = runtime.states[ContextId("leaf")].record
    [rule] = leaf.declarations.permissions.rules
    assert (rule.object, rule.level) == (_EVERYTHING, PermissionLevel.NONE)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "forged",
    (
        {"owner_context_id": "parent"},
        {"provenance": "approved_request", "approval_message_id": "request"},
    ),
)
async def test_permission_authoring_cannot_forge_a_rule_owner_or_approval_origin(
    tmp_path, forged
):
    app, runtime = _boundary(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf/permissions",
            headers={"Idempotency-Key": "forged-rule"},
            json={
                "expected_revision": 0,
                "permissions": {
                    "rules": [{**_draft(_binding_requirement()), **forged}]
                },
            },
        )
    assert response.status_code == 422, response.text
    assert runtime.commands == []


@pytest.mark.anyio
async def test_a_catalog_rule_is_stored_and_the_catalog_needs_none(tmp_path):
    app, runtime = _boundary(tmp_path)
    requirement = PermissionRequirement(
        object=PluginCatalogPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, catalog_identity="plugins"
        ),
        level=PermissionLevel.READ_WRITE,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf/permissions",
            headers={"Idempotency-Key": "catalog"},
            json={
                "expected_revision": 0,
                "permissions": {"rules": [_draft(requirement)]},
            },
        )
    assert response.status_code == 200, response.text
    goal_epoch = runtime.states[ContextId("leaf")].record.permission_goal_epoch
    for identity in ("plugins", "another-catalog"):
        asked = requirement.model_copy(
            update={
                "object": requirement.object.model_copy(
                    update={"catalog_identity": identity}
                )
            }
        )
        assert resolve_context_permissions(
            _leaf_lineage(runtime), (asked,), goal_epoch=goal_epoch
        ).permits_effect


@pytest.mark.anyio
async def test_native_configuration_rejects_a_retired_task_scope_without_writing(
    tmp_path,
):
    app, runtime = _boundary(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf/permissions",
            headers={"Idempotency-Key": "retired-scope"},
            json={
                "expected_revision": 0,
                "owner_scope": "task",
                "permissions": {},
            },
        )
    assert response.status_code == 422, response.text
    assert runtime.commands == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "patch",
    [
        {},
        {"title": None},
        {"instructions": None},
        {"title": " "},
        {"instructions": " "},
        {"args": {"source": "foreign"}},
        {"parent_context_id": "foreign"},
    ],
)
async def test_metadata_patch_refuses_empty_null_blank_or_nonmetadata_fields(
    tmp_path, patch
):
    app, runtime = _boundary(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://native.test"
    ) as client:
        response = await client.patch(
            "/ui-api/v1/contexts/leaf",
            headers={"Idempotency-Key": "invalid"},
            json={"expected_revision": 0, **patch},
        )
    assert response.status_code == 422, response.text
    assert runtime.commands == []
