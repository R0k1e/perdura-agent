"""Read a Context's Run phases from a Host served in another process.

A test that drives `perdura start` or `perdura run --connect` cannot read the
Host's committed state in process. It signs in the way the Dashboard does and
reads the Context's Runs, which the Dashboard lists newest first.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
from perdura.infra.persistence.security.api_token import InstanceApiToken

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_POLL_SECONDS = 0.2


async def served_dashboard_get(
    origin: str, instance_dir: Path, path: str
) -> dict[str, object]:
    """Sign in to the served Dashboard with the Instance token and read `path`."""

    token = InstanceApiToken(instance_dir).read()
    async with httpx.AsyncClient(
        base_url=origin,
        timeout=httpx.Timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        trust_env=False,
    ) as client:
        issued = await client.post(
            "/ui-api/v1/auth/sign-in-codes",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "code"},
        )
        assert issued.status_code == 200, issued.text
        session = await client.post(
            "/ui-api/v1/auth/session",
            json={"code": issued.json()["code"]},
            headers={"Idempotency-Key": "session"},
        )
        assert session.status_code == 204, session.text
        response = await client.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    return body


async def served_run_phases(
    origin: str, instance_dir: Path, context_id: str
) -> list[str]:
    """The Context's Run phases, newest first."""

    runs = await served_dashboard_get(
        origin, instance_dir, f"/ui-api/v1/contexts/{context_id}/inferences"
    )
    items = runs["items"]
    assert isinstance(items, list)
    phases = [item["phase"] for item in items]
    assert all(isinstance(phase, str) for phase in phases), phases
    return phases


async def wait_for_served_run_success(
    origin: str, instance_dir: Path, context_id: str
) -> None:
    """Wait until the Context's latest Run succeeded.

    A failed phase is not final while the runtime still owes the Run a
    replacement, so only success ends the wait; the shared backstop reports the
    phases last read.
    """

    phases: list[str] = []
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                phases = await served_run_phases(origin, instance_dir, context_id)
                if phases and phases[0] == "succeeded":
                    return
                await anyio.sleep(_POLL_SECONDS)
    except TimeoutError as error:
        raise AssertionError(
            f"the Context's latest Run did not succeed; phases={phases!r}"
        ) from error
