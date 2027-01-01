"""The Dashboard names the unmet prerequisite, not the observation it blocked.

Real host lifespan, real HTTP request, real subprocess boundary: only the
`tailscale` executable itself is a fixture, because an unreachable daemon is
exactly a property of what that executable answers. Mocking the CLI seam would
mock the boundary the defect lives on.
"""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.infra.runtime.config import runtime_queries
from perdura.infra.transport.remote_access import login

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
        (
            "failed to connect to local Tailscale service; is Tailscale running?",
            "Failed to connect to local Tailscale daemon for /localapi/v0/serve-config; "
            "not running? Error: dial unix /var/run/tailscale/tailscaled.sock: connect: no such file or directory",
            "daemon-not-running",
            "setup",
        ),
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
  *"connect to local Tailscale"*) printf '%s\\n' "$value" >&2; exit 1 ;;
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


_RUNNING = """echo '{"BackendState":"Running","TailscaleIPs":["100.64.0.1"]}'"""
_STARTING = """echo '{"BackendState":"Starting"}'"""
_OFF = """echo '{"Web":{}}'"""
_ON = """echo '{"Web":{"test.example.ts.net:8443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8765"}}}},"AllowFunnel":{"test.example.ts.net:8443":true}}'"""
_SIGNED_OUT = """echo '{"BackendState":"NeedsLogin"}'"""
_MIXED = _ON.replace('"/":', '"/other":{"Proxy":"http://127.0.0.1:9999"},"/":')
_DOWN = f"echo '{_STATUS_STDERR}' >&2; exit 1"
_UNKNOWN = "funnel-status-unavailable"
_BAD = "funnel-status-malformed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "funnel", "reason", "action"),
    [
        pytest.param(None, "exit 1", "client-not-installed", None, id="absent"),
        pytest.param(
            _SIGNED_OUT,
            _OFF,
            "device-not-signed-in",
            "login",
            id="signed-out",
        ),
        pytest.param(
            """echo '{"BackendState":"Stopped"}'; exit 1""",
            "exit 1",
            "daemon-not-running",
            "setup",
            id="stopped",
        ),
        pytest.param(_DOWN, "exit 1", "daemon-not-running", "setup", id="no-daemon"),
        pytest.param(
            _SIGNED_OUT,
            "exit 1",
            "device-not-signed-in",
            "login",
            id="idle-listener-failure",
        ),
        pytest.param(
            _SIGNED_OUT,
            "echo broken",
            "device-not-signed-in",
            "login",
            id="idle-malformed",
        ),
        pytest.param(
            _RUNNING, _MIXED, "funnel-port-conflict", "disable", id="mixed-conflict"
        ),
        pytest.param(_RUNNING, _OFF, "daemon-ready", "enable", id="off"),
        pytest.param(_RUNNING, _ON, "daemon-ready", "disable", id="on"),
        pytest.param(_STARTING, _OFF, "daemon-ready", "enable", id="starting-off"),
        pytest.param(_STARTING, _ON, "daemon-ready", "disable", id="starting-on"),
        pytest.param(
            _STARTING, "exit 1", _UNKNOWN, "disable", id="starting-unreadable"
        ),
        pytest.param(
            """echo '{"BackendState":"InUseOtherUser"}'""",
            _OFF,
            _UNKNOWN,
            "disable",
            id="other-user",
        ),
        pytest.param("exec sleep 30", _OFF, _UNKNOWN, "disable", id="status-timeout"),
        pytest.param("echo broken", _OFF, _BAD, "disable", id="status-garbage"),
        pytest.param(
            "echo denied >&2; exit 1", _OFF, _UNKNOWN, "disable", id="status-error"
        ),
        pytest.param(_RUNNING, "exit 1", _UNKNOWN, "disable", id="funnel-error"),
        pytest.param(
            _RUNNING, "exec sleep 30", _UNKNOWN, "disable", id="funnel-timeout"
        ),
        pytest.param(_RUNNING, "echo broken", _BAD, "disable", id="funnel-garbage"),
        pytest.param(_RUNNING, """echo '{"Web":42}'""", _BAD, "disable", id="bad-web"),
        pytest.param(
            _RUNNING,
            """echo '{"AllowFunnel":"yes"}'""",
            _BAD,
            "disable",
            id="bad-allow",
        ),
    ],
)
async def test_access_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str | None,
    funnel: str,
    reason: str,
    action: str | None,
) -> None:
    async def ready(url: str) -> bool:
        assert url == "https://test.example.ts.net:8443"
        return True

    monkeypatch.setattr(
        login,
        "TailscaleFunnelController",
        partial(login.TailscaleFunnelController, origin_probe=ready),
    )
    monkeypatch.setattr(
        runtime_queries, "remote_access_client_installed", lambda: status is not None
    )
    executable = tmp_path / "tailscale"
    attempts = tmp_path / "closed"
    executable.write_text(
        f"""#!/bin/sh
if [ "$1" = "status" ]; then
  {status or "exit 127"}
elif [ "$2" = "status" ]; then
  {funnel}
elif [ "$4" = "off" ]; then
  echo off >> '{attempts}'
  exit 1
else
  exit 1
fi
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    app = create_test_http_app(tmp_path / "instance", dashboard_port=8765)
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
            assert access["reason"]["kind"] == reason, access
            assert access["primary_action"] == action
            expected_mapping = (
                "open"
                if funnel in (_ON, _MIXED)
                else "unknown"
                if reason in (_UNKNOWN, _BAD)
                else "closed"
            )
            if status == _SIGNED_OUT:
                assert access["phase"] == "signed-out"
                assert access["reason"]["detail"] is None
            assert access["mapping"] == expected_mapping
            if action == "disable":
                closed = await client.post(
                    "/ui-api/v1/backend/remote-access/disable",
                    headers={"Idempotency-Key": "close", "X-Request-ID": "close"},
                )
                assert closed.raise_for_status().json()["primary_action"] == "disable"
                if funnel == _MIXED:
                    # Off would take down the other target as well.
                    assert not attempts.exists()
                    assert closed.json()["mapping"] == "open"
                else:
                    assert attempts.read_text().splitlines() == ["off"]
            else:
                assert not attempts.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("approval", [True, False], ids=["approval", "failed"])
@pytest.mark.parametrize(
    ("after", "mapping"),
    [
        (_OFF, "closed"),
        (_ON, "open"),
        ("exit 1", "unknown"),
        ("echo broken", "unknown"),
    ],
)
async def test_enable_reads_the_mapping_after_an_unsuccessful_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    approval: bool,
    after: str,
    mapping: str,
) -> None:
    executable = tmp_path / "tailscale"
    commands = tmp_path / "commands"
    url = "https://login.tailscale.com/a/funnel"
    detail = f"authorize at {url}" if approval else "permission denied"
    executable.write_text(
        f"""#!/bin/sh
if [ "$1" = "status" ]; then
  {_RUNNING}
elif [ "$2" = "status" ]; then
  echo status >> '{commands}'
  if [ -f '{tmp_path / "attempted"}' ]; then
    {after}
  else
    {_OFF}
  fi
else
  echo enable >> '{commands}'
  touch '{tmp_path / "attempted"}'
  echo '{detail}' >&2
  exit 1
fi
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    app = create_test_http_app(tmp_path / "instance", dashboard_port=8765)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.post(
                "/ui-api/v1/backend/remote-access/enable",
                headers={"Idempotency-Key": "enable", "X-Request-ID": "enable"},
            )
            access = response.raise_for_status().json()
            assert access["mapping"] == mapping
            assert commands.read_text().splitlines()[-3:] == [
                "status",
                "enable",
                "status",
            ]
            assert access["phase"] == ("approval-required" if approval else "failed")
            assert access["authorization_url"] == (url if approval else None)
            assert access["primary_action"] == "enable"
            assert access["pairing"] is None
            if not approval:
                assert access["reason"]["detail"] == detail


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
