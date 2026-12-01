from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import pytest
from helpers.http_app import create_test_http_app
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.sdk import ContextCreateRequest

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


async def test_owner_can_locate_and_rotate_the_instance_api_token(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"

    async def command(operation: str) -> dict[str, str]:
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(instance),
                "api-token",
                operation,
            ],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
            check=False,
        )
        assert completed.returncode == 0, completed.stderr.decode()
        return json.loads(completed.stdout)

    located = await command("path")
    path = Path(located["path"])
    first = path.read_text().strip()
    app = create_test_http_app(instance)
    async with app.router.lifespan_context(app), serve_http_app(app) as origin:
        lock_path = instance_lock_path(instance)
        holder = read_instance_lock_holder(lock_path)
        assert holder is not None
        lock_path.write_text(
            holder.model_copy(update={"listen_origin": origin}).model_dump_json()
        )
        rotated = await command("rotate")
        second = path.read_text().strip()

    assert path.is_relative_to(instance)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(first) >= 32
    assert len(second) >= 32
    assert first != second
    assert located == rotated == {"path": str(path)}


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The argv variants select public remote/session transport operations with synthetic credentials; the runtime is proved before the test and no package installation is requested.",
)
@pytest.mark.parametrize(
    "external_file", [False, True], ids=["selected-instance", "explicit-file"]
)
@pytest.mark.parametrize("command", ["run", "session"])
async def test_remote_cli_sends_the_owner_token_only_in_authorization(
    tmp_path: Path, external_file: bool, command: str
) -> None:
    instance = tmp_path / "instance"
    authority = InstanceApiToken(instance)
    token = authority.ensure()
    arguments = [sys.executable, "-m", "perdura", command]
    if command == "run":
        arguments.extend(
            ["Read a file", "--model", "test-model", "--mcp-servers", "[]"]
        )
    if external_file:
        credential = tmp_path / "remote-api-token"
        credential.write_text(token)
        credential.chmod(0o600)
        arguments.extend(["--api-token-file", str(credential)])

    with WireRecordingOrigin(host="127.0.0.1") as origin:
        arguments.extend(["--connect", origin.url("")])
        completed = await anyio.run_process(
            arguments,
            input=json.dumps(
                {
                    "kind": "session.start",
                    "request_id": "token-start",
                    "task": "Read a file",
                    "spec": {"model_id": "test-model", "mcp_servers": []},
                }
            ).encode()
            + b"\n",
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
            check=False,
        )
        request = origin.only_request_for("/api/v1/contexts")

    assert request.method == "POST"
    creation = ContextCreateRequest.model_validate_json(request.payload)
    assert creation.goal == "Read a file"
    assert creation.args.root == {}
    assert creation.spec.model_id == "test-model"
    assert creation.spec.mcp_servers == []
    assert dict(request.headers)["authorization"] == f"Bearer {token}"
    assert token.encode() not in request.payload
    assert token.encode() not in completed.stdout + completed.stderr
    if command == "session":
        assert all(
            json.loads(line)["kind"] == "error"
            for line in completed.stdout.splitlines()
        )


async def test_remote_session_without_an_owner_credential_has_a_structured_error(
    tmp_path: Path,
) -> None:
    completed = await anyio.run_process(
        [sys.executable, "-m", "perdura", "session", "--connect", "http://127.0.0.1:9"],
        input=b"",
        env=host_subprocess_environment(
            PERDURA_INSTANCE_DIR=str(tmp_path / "uninitialized")
        ),
        check=False,
    )
    assert completed.returncode == 2
    assert completed.stderr == b""
    output = json.loads(completed.stdout)
    assert output["kind"] == "error"
    assert output["code"] == "invalid_state"


pytestmark = pytest.mark.contract_family("cli.public")


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Only the fixed start/dashboard variants are parametrized; the selector supplies the prepared runtime and these commands print sign-in information.",
)
async def test_dashboard_and_start_attach_print_single_use_sign_in_urls(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    app = create_test_http_app(instance)
    async with app.router.lifespan_context(app), serve_http_app(app) as origin:
        lock_path = instance_lock_path(instance)
        holder = read_instance_lock_holder(lock_path)
        assert holder is not None
        lock_path.write_text(
            holder.model_copy(update={"listen_origin": origin}).model_dump_json()
        )
        token = InstanceApiToken(instance).read()
        async with httpx.AsyncClient(base_url=origin) as browser:
            for command in ("dashboard", "start"):
                completed = await anyio.run_process(
                    [
                        sys.executable,
                        "-m",
                        "perdura",
                        "--instance",
                        str(instance),
                        command,
                        "--no-open",
                    ],
                    env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(instance)),
                    check=False,
                )
                assert completed.returncode == 0, completed.stderr.decode()
                sensitive_token = token.encode()
                assert sensitive_token not in completed.stdout + completed.stderr
                link = next(
                    line.removeprefix("Dashboard: ")
                    for line in completed.stdout.decode().splitlines()
                    if line.startswith("Dashboard: ")
                )
                selected = urlsplit(link)
                assert f"{selected.scheme}://{selected.netloc}" == origin
                assert selected.path == "/dashboard/ui"
                assert selected.query == ""
                code = parse_qs(selected.fragment)["code"][0]
                exchanged = await browser.post(
                    "/ui-api/v1/auth/session",
                    json={"code": code},
                    headers={"Idempotency-Key": "cli-browser-exchange"},
                )
                assert exchanged.status_code == 204
                assert (await browser.get("/ui-api/v1/auth/session")).status_code == 204
                replayed = await browser.post(
                    "/ui-api/v1/auth/session",
                    json={"code": code},
                    headers={"Idempotency-Key": "cli-browser-exchange"},
                )
                assert replayed.status_code == 401
