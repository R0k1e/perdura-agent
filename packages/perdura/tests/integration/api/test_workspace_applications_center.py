"""The Apps center lists the apps Personal and open workspaces own, on a real Host."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.app_plugins import APP_PLUGIN, APP_VERSION, ship_app_plugin
from helpers.host_context_observation import wait_for_personal_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.contracts.dashboard.contexts import DashboardApplicationListView

pytestmark = pytest.mark.contract_family("public.api")


def test_the_apps_center_lists_each_open_workspace_s_own_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ship_app_plugin(tmp_path / "authored", monkeypatch)
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        portal = client.portal
        if portal is None:
            raise RuntimeError("The HTTP client has no active Host lifespan portal")
        personal = str(
            portal.call(wait_for_personal_context, host_server_state(app).services)
        )

        def workspace(name: str) -> str:
            created = client.post(
                "/ui-api/v1/contexts",
                json={"name": name},
                headers={"Idempotency-Key": f"create-{name}"},
            )
            assert created.status_code == 200, created.text
            return created.json()["context_id"]

        def listed() -> DashboardApplicationListView:
            response = client.get("/ui-api/v1/applications")
            assert response.status_code == 200, response.text
            return DashboardApplicationListView.model_validate(response.json())

        keeper = workspace("Habits")
        other = workspace("Errands")
        plugins = client.get(f"/ui-api/v1/contexts/{keeper}/plugins")
        assert plugins.status_code == 200, plugins.text
        bound = client.patch(
            f"/ui-api/v1/contexts/{keeper}/plugins/{APP_PLUGIN}/binding",
            json={
                "expected_revision": plugins.json()["revision"],
                "decision": "bind",
                "version": APP_VERSION,
            },
            headers={"Idempotency-Key": "bind-the-app"},
        )
        assert bound.status_code == 200, bound.text

        # Personal owns the shipped app as it owns every built-in package, and
        # the keeper now owns its own binding of it.
        before = listed()
        assert {source.context_id for source in before.sources} == {
            personal,
            keeper,
            other,
        }
        assert sorted(
            (item.context_id, item.plugin_name) for item in before.items
        ) == sorted([(personal, APP_PLUGIN), (keeper, APP_PLUGIN)])
        for row in before.items:
            page = client.get(f"/ui-api/v1/contexts/{row.context_id}/applications")
            assert page.status_code == 200, page.text
            assert row.id in {item["id"] for item in page.json()["items"]}
            opened = client.get(row.src)
            assert opened.status_code == 200, opened.text
            assert "<title>Habit tracker</title>" in opened.text
        # The other workspace shows the app it inherits, which it does not own.
        inherited = client.get(f"/ui-api/v1/contexts/{other}/applications")
        assert inherited.status_code == 200, inherited.text
        assert APP_PLUGIN in {item["plugin_name"] for item in inherited.json()["items"]}

        detail = client.get(f"/ui-api/v1/contexts/{keeper}")
        assert detail.status_code == 200, detail.text
        archived = client.post(
            f"/ui-api/v1/workspaces/{keeper}:archive",
            params={"wait_for_archived": "true"},
            json={"expected_revision": detail.json()["revision"]},
            headers={"Idempotency-Key": "archive-the-keeper"},
        )
        assert archived.status_code == 200, archived.text

        after = listed()
        assert {source.context_id for source in after.sources} == {personal, other}
        assert [(item.context_id, item.plugin_name) for item in after.items] == [
            (personal, APP_PLUGIN)
        ]
