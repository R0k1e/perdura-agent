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
    return await _access(root)


async def _access(root: Path) -> JsonObject:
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
    ("status", "funnel", "expected", "action"),
    [
        (
            '{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}',
            "error",
            "funnel-status-unavailable",
            "disable",
        ),
        (
            '{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}',
            "broken",
            "funnel-status-malformed",
            "disable",
        ),
        (
            '{"BackendState":"Starting"}',
            "error",
            "funnel-status-unavailable",
            "disable",
        ),
        ('{"BackendState":"Starting"}', "broken", "funnel-status-malformed", "disable"),
        ('{"BackendState":"Starting"}', "{}", "daemon-ready", "enable"),
        (
            '{"BackendState":"InUseOtherUser"}',
            "error",
            "funnel-status-unavailable",
            "disable",
        ),
        ("error", "error", "funnel-status-unavailable", "disable"),
        ("broken", "error", "funnel-status-malformed", "disable"),
        ("stopped", "error", "daemon-not-running", "setup"),
        ("running", "error", "funnel-status-unavailable", "disable"),
        ('{"BackendState":"Stopped"}', "error", "daemon-not-running", "setup"),
    ],
)
async def test_access_requires_a_readable_status_before_enabling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    funnel: str,
    expected: str,
    action: str,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "tailscale"
    cli.write_text(
        """#!/bin/sh
case "$1" in
  status) value="$STATUS" ;;
  funnel) value="$FUNNEL" ;;
  *) exit 1 ;;
esac
case "$value" in
  stopped) echo "FAILED TO CONNECT TO LOCAL TAILSCALE service" >&2; exit 1 ;;
  running) echo "Failed to connect to local Tailscale which appears to be running" >&2; exit 1 ;;
  error) exit 1 ;;
  *) printf '%s\\n' "$value" ;;
esac
"""
    )
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STATUS", status)
    monkeypatch.setenv("FUNNEL", funnel)
    access = await _access(tmp_path)
    assert access["reason"]["kind"] == expected, access
    assert access["primary_action"] == action, access
    assert access["remote_url"] is None
    if action == "disable":
        assert access["guide"] == []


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


pytestmark = pytest.mark.xdist_group("unreachable-daemon-access")
