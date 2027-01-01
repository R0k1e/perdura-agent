"""Operator always-allow for an external command's environment."""

import httpx


async def preauthorize_host_execution(dashboard: httpx.AsyncClient) -> None:
    """Permit shell.external for this Host.

    A stored permission rule does not grant the leaving. Always allow does,
    under both approval policies.
    """

    response = await dashboard.patch(
        "/ui-api/v1/settings/instance",
        headers={"Idempotency-Key": "host-execution-always-allow"},
        json={
            "execution": {"always_allow": [{"kind": "shell-external", "target": "*"}]}
        },
    )
    assert response.status_code == 200, response.text
