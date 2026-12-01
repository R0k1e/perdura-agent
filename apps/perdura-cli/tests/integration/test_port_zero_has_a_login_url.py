"""Ephemeral-port startup publishes the endpoint the person can sign into."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("cli.public")


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="env -i launches only the prepared perdura CLI with an explicit scratch HOME, instance and ephemeral port; it installs nothing.",
)
async def test_port_zero_prints_a_working_login_and_status(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    home = tmp_path / "home"
    home.mkdir()
    environment = host_subprocess_environment(
        HOME=str(home), PERDURA_INSTANCE_DIR=str(instance)
    )
    argv = [
        "env",
        "-i",
        *(f"{key}={value}" for key, value in environment.items()),
        sys.executable,
        "-m",
        "perdura",
        "--instance",
        str(instance),
    ]
    async with await anyio.open_process(
        [*argv, "start", "--port", "0", "--no-open", "--stop-on-stdin-eof"],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as runtime:
        try:
            assert runtime.stdout is not None
            received = bytearray()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (
                    match := re.search(
                        rb"http://127\.0\.0\.1:\d+/dashboard/ui#code=[A-Za-z0-9_-]{43}",
                        received,
                    )
                ) is None:
                    received.extend(await runtime.stdout.receive())
                    for endpoint in re.findall(
                        rb"http://127\.0\.0\.1:\d+/dashboard/ui", received
                    ):
                        assert urlsplit(endpoint.decode()).port != 0
            url = match[0].decode()
            parsed = urlsplit(url)
            assert parsed.port is not None and parsed.port > 0
            advertised = re.findall(rb"http://127\.0\.0\.1:\d+/dashboard/ui", received)
            assert advertised
            assert all(
                urlsplit(endpoint.decode()).port == parsed.port
                for endpoint in advertised
            )
            origin = f"{parsed.scheme}://{parsed.netloc}"
            code = parse_qs(parsed.fragment)["code"][0]
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                page = await client.get(parsed.path)
                assert page.status_code == 200
                session = await client.post(
                    "/ui-api/v1/auth/session",
                    json={"code": code},
                    headers={"Idempotency-Key": "initial-login"},
                )
                assert session.status_code == 204, session.text
                authenticated = await client.get("/ui-api/v1/auth/session")
                assert authenticated.status_code == 204
                backend = await client.get(
                    "/ui-api/v1/backend/section", params={"surface_kind": "web-browser"}
                )
                assert backend.status_code == 200, backend.text
                assert (
                    urlsplit(backend.json()["access"]["local_url"]).port == parsed.port
                )
            status = await anyio.run_process(
                [*argv, "status", "--json"], env=environment, check=False
            )
            assert status.returncode == 0, status.stderr.decode()
            payload = json.loads(status.stdout)
            dashboard = payload["dashboard"]
            assert dashboard["running_origin"] == origin
            assert urlsplit(dashboard["url"]).port == parsed.port
            assert urlsplit(dashboard["setup_url"]).port == parsed.port
            assert payload["host"]["state"] == "held"
            assert payload["host"]["health"] == "running"
            summary = await anyio.run_process(
                [*argv, "status"], env=environment, check=False
            )
            assert summary.returncode == 0, summary.stderr.decode()
            lines = summary.stdout.decode().splitlines()
            fields = dict(line.split(": ", 1) for line in lines if ": " in line)
            assert lines[0].split()[-1] == payload["version"]
            host = fields["Host"]
            assert host.split(" (")[0] == payload["host"]["health"]
            assert str(payload["host"]["holder"]["pid"]) in host
            assert host.endswith(origin)
            assert fields["Dashboard"] == dashboard["url"]
            assert fields["Instance"] == payload["instance_dir"]
        finally:
            if runtime.returncode is None:
                runtime.terminate()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await runtime.wait()
