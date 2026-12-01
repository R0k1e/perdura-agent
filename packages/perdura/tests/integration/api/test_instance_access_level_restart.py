"""An instance sandbox is stored on the instance document and persists."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.json_narrowing import as_dict, as_list

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


def _field(document: object, key: str) -> dict[str, object]:
    fields = as_list(
        as_dict(document, description="settings document")["fields"],
        description="settings fields",
    )
    return next(
        field
        for field in (as_dict(item, description="settings field") for item in fields)
        if field["key"] == key
    )


async def _instance_sandbox(host: LaneHost) -> dict[str, object]:
    document = await host.http.get("/ui-api/v1/settings/instance")
    assert document.status_code == 200, document.text
    return _field(document.json(), "execution.sandbox")


async def test_a_stated_instance_sandbox_persists_across_host_start(
    tmp_path: Path,
) -> None:
    store_root = tmp_path / "instance"
    async with open_lane_host(store_root) as host:
        patched = await host.http.patch(
            "/ui-api/v1/settings/instance",
            json={"execution": {"sandbox": "read-only"}},
            headers=headers("instance-sandbox-patch", "instance-sandbox"),
        )
        assert patched.status_code == 200, patched.text
        stated = _field(patched.json(), "execution.sandbox")
        assert stated["local_value"] == "read-only"
        assert stated["effective_value"] == "read-only"
        # The old access_level restart delay is gone. Sandbox is not restart_required.
        assert stated["metadata"] is None

    async with open_lane_host(store_root) as restarted:
        applied = await _instance_sandbox(restarted)
        assert applied["local_value"] == "read-only"
        assert applied["effective_value"] == "read-only"
        assert applied["metadata"] is None
