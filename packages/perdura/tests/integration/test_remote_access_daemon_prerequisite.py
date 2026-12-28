"""The Dashboard names the unmet prerequisite, not the observation it blocked.

Real host lifespan, real HTTP request, real subprocess boundary: only the
`tailscale` executable itself is a fixture, because an unreachable daemon is
exactly a property of what that executable answers. Mocking the CLI seam would
mock the boundary the defect lives on.
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject

_STATUS_STDERR = (
    "failed to connect to local Tailscale daemon for /localapi/v0/status; "
    "is Tailscale running?"
)
_SERVE_STDERR = (
    "getting serve config: Failed to connect to local Tailscale daemon "
    "for /localapi/v0/serve-config"
)


def _install_unreachable_daemon_cli(bin_dir: Path) -> None:
    """A `tailscale` that is installed and answers nothing, like a dead daemon."""

    bin_dir.mkdir(parents=True)
    executable = bin_dir / "tailscale"
    executable.write_text(
        f"""#!/bin/sh
if [ "$1" = "funnel" ]; then
  printf '%s\\n' '{_SERVE_STDERR}' >&2
  exit 1
fi
printf '%s\\n' '{_STATUS_STDERR}' >&2
exit 1
""",
        encoding="utf-8",
    )
    executable.chmod(0o755)


async def _read_backend_access(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    _install_unreachable_daemon_cli(root / "bin")
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join((str(root / "bin"), os.environ.get("PATH", ""))),
    )
    app = create_test_http_app(root / "instance")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.get(
                "/ui-api/v1/backend/section",
                params={"surface_kind": "web-browser"},
            )
    response.raise_for_status()
    section = response.json()
    access = section["access"]
    if not isinstance(access, dict):
        raise TypeError(f"backend section access is not an object: {access!r}")
    return access


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("response", "off"),
    [
        ("exit 1", "exit 1"),
        ("exec sleep 30", "exit 0"),
        ("echo broken", "exit 0"),
        ("echo '{\"Web\": 42}'", "exit 0"),
        ('echo \'{"AllowFunnel": "yes"}\'', "exit 0"),
    ],
)
async def test_unknown_funnel_can_be_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: str, off: str
) -> None:
    executable = tmp_path / "tailscale"
    attempts = tmp_path / "closed"
    executable.write_text(
        f"""#!/bin/sh
if [ "$1" = "status" ]; then
  echo '{{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}}'
elif [ "$2" = "status" ]; then
  {response}
elif [ "$4" = "off" ]; then
  echo off >> '{attempts}'
  {off}
else
  exit 1
fi
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            section = await client.get(
                "/ui-api/v1/backend/section", params={"surface_kind": "web-browser"}
            )
            access = section.raise_for_status().json()["access"]
            assert access["phase"] == "failed"
            assert access["primary_action"] == "disable", access
            closed = await client.post(
                "/ui-api/v1/backend/remote-access/disable",
                headers={"Idempotency-Key": "close", "X-Request-ID": "close"},
            )
            result = closed.raise_for_status().json()
            assert result["phase"] == "failed"
            assert result["primary_action"] == "disable"
            assert attempts.read_text().splitlines() == ["off"]


async def _backend_access(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """One GET of the Backend section serves every reader below."""
    return await observed_once(
        module_temp_root,
        "unreachable-daemon-access",
        lambda attempt_root: _read_backend_access(attempt_root, monkeypatch),
    )


@pytest.mark.anyio
async def test_unreachable_daemon_is_reported_as_the_daemon_not_as_serve(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access = await _backend_access(module_temp_root, monkeypatch)

    assert access["reason"]["kind"] == "daemon-not-running"
    assert access["phase"] == "unavailable"
    assert access["primary_action"] == "setup"
    assert access["guide"] == ["perdura remote-access setup"]


@pytest.mark.anyio
async def test_unreachable_daemon_carries_the_command_output_as_evidence(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access = await _backend_access(module_temp_root, monkeypatch)

    detail = access["reason"]["detail"]
    assert isinstance(detail, str)
    assert _STATUS_STDERR in detail


@pytest.mark.anyio
async def test_unreachable_daemon_projects_no_remote_authority(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access = await _backend_access(module_temp_root, monkeypatch)

    assert access["remote_url"] is None
    assert access["authorization_url"] is None
    assert access["host_login_name"] is None


pytestmark = [
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.xdist_group("unreachable-daemon-access"),
]
