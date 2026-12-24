"""The real Host seeds its ordinary personal Context from reconciled Built-ins."""

from pathlib import Path

import httpx
import pytest
from anyio import Event, create_task_group, wait_all_tasks_blocked
from helpers.http_app import create_test_http_app, http_app_token
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.contracts.dashboard.contexts import DashboardPersonalContextView
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningIntent,
)
from perdura.primitive.identities import PrincipalId, RequestId

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
async def test_public_factory_opens_with_a_usable_personal_context_and_reopens_it(
    tmp_path: Path,
) -> None:
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    identifiers = []
    for index in range(2):
        async with factory.open(
            config=None,
            store_root=tmp_path / "instance",
            shutdown_deadline=10.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as services:
            personal = (
                await services.contexts.read(
                    BoundaryCallContext(
                        request_id=RequestId(f"personal-open-{index}"),
                        source_plane=BoundarySourcePlane.DASHBOARD,
                        principal_id=PrincipalId("local-operator"),
                        capabilities=frozenset(),
                        trace_context=BoundaryTraceContext(),
                    ),
                    services.contexts.queries.personal,
                )
            ).unwrap()
            assert personal.responsible is not None
            identifiers.append(personal.context_id)
    assert identifiers[0] == identifiers[1]


@pytest.mark.anyio
async def test_public_factory_waits_for_personal_provisioning_before_yielding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = Event()
    release = Event()
    opened = Event()
    completed: list[ContextDirectoryEntry] = []
    real_create = ContextProvisioningService.create

    async def gated_create(
        service: ContextProvisioningService, intent: ContextProvisioningIntent
    ) -> ContextDirectoryEntry:
        entered.set()
        await release.wait()
        result = await real_create(service, intent)
        completed.append(result)
        return result

    monkeypatch.setattr(ContextProvisioningService, "create", gated_create)

    async def open_and_close() -> None:
        async with DefaultApplicationServicesFactory(
            plugin_package_roots=plugin_package_root_store_for_tests()
        ).open(
            config=None,
            store_root=tmp_path / "instance",
            shutdown_deadline=10.0,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            opened.set()

    async with create_task_group() as tasks:
        tasks.start_soon(open_and_close)
        await entered.wait()
        try:
            await wait_all_tasks_blocked()
            assert not opened.is_set()
            assert completed == []
        finally:
            release.set()
    assert opened.is_set()
    assert len(completed) == 1


@pytest.mark.anyio
async def test_fresh_host_seeds_and_reopens_the_same_personal_context(
    tmp_path: Path,
) -> None:
    """The first Host seeds the personal Context, whose settings and permissions
    an operator reads without activating plugins; a reopened Host returns it."""

    store = tmp_path / "instance"
    identifiers = []
    for opening in range(2):
        app = create_test_http_app(store)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as client:
                response = await client.get("/ui-api/v1/personal-context")
                assert response.status_code == 200, response.text
                personal = DashboardPersonalContextView.model_validate(response.json())
                assert personal.responsible is not None
                identifiers.append(personal.context_id)
                if opening == 0:
                    settings = await client.get(
                        f"/ui-api/v1/contexts/{personal.context_id}/settings"
                    )
                    assert settings.status_code == 200, ("settings", settings.text)
                    permissions = await client.get(
                        f"/ui-api/v1/contexts/{personal.context_id}/permissions"
                    )
                    assert permissions.status_code == 200, (
                        "permissions",
                        permissions.text,
                    )
    assert identifiers[0] == identifiers[1]
