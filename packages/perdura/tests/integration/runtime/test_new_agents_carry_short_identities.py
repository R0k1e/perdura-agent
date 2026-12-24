"""A real Host names Personal and every created workspace with a short identity."""

from pathlib import Path

import pytest
from helpers.conversation_runs import permitted_personal_context
from helpers.http_sdk_lane_app import headers, open_lane_host
from perdura.primitive.object_identity import ObjectKind, is_short_object_id

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def test_personal_and_created_workspaces_carry_short_agent_identities(
    tmp_path: Path,
) -> None:
    async with open_lane_host(tmp_path) as host:
        personal_id = await permitted_personal_context(host)
        created = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Short identity workspace"},
            headers=headers("short-identity-1", "short-identity-1"),
        )
        assert created.status_code == 200, created.text
        workspace_id = str(created.json()["context_id"])
        retried = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Short identity workspace"},
            headers=headers("short-identity-1", "short-identity-1"),
        )

    assert is_short_object_id(personal_id, ObjectKind.AGENT)
    assert is_short_object_id(workspace_id, ObjectKind.AGENT)
    assert retried.status_code == 200, retried.text
    assert str(retried.json()["context_id"]) == workspace_id
