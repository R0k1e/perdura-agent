"""The remote CLI reaches a network endpoint without a stored rule.

A permission-rule draft is not a creation field. --permissions is unknown.
Retired widening flags still have no host HTTP effect.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_outcome,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ScriptedTurn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest
from pydantic import TypeAdapter
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


@asynccontextmanager
async def _served_cli_host(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
) -> AsyncIterator[tuple[str, Path, list[tuple[str, str, bytes]]]]:
    observed: list[tuple[str, str, bytes]] = []
    async with scripted_inference(root / "instance", monkeypatch, responses):
        app = create_test_http_app(root / "instance")

        @app.middleware("http")
        async def observe_http(
            request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            observed.append((request.method, request.url.path, await request.body()))
            return await call_next(request)

        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                credential = root / "cli-api-token"
                credential.write_text(http_app_token(app), encoding="utf-8")
                credential.chmod(0o600)
                yield base_url, credential, observed


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Runs only the prepared Python remote CLI against the allocated scratch Host with explicit token and HOME; additional argv supplies a retired option, never installation commands.",
)
async def _run_cli(
    root: Path, base_url: str, credential: Path, arguments: Sequence[str]
) -> subprocess.CompletedProcess[bytes]:
    home = root / "cli-home"
    home.mkdir(exist_ok=True)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "run",
                "Read the exact authorized HTTP endpoint.",
                "--connect",
                base_url,
                "--api-token-file",
                str(credential),
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
                *arguments,
            ],
            env=host_subprocess_environment(
                HOME=str(home), PERDURA_INSTANCE_DIR=str(root / "cli-instance")
            ),
            check=False,
        )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds one fixed web GET with quoted fixture URL and query data; it reports the typed operation error or parks on the owned request handle, without constructing executable installation source.",
)
def _request_program(url: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Request the exact endpoint and retain a structured refusal if denied.",
        "from perdura.abi.execution.syscall import OperationFailed\n"
        "try:\n"
        f"    requested = await web.request('GET', {url!r}, params={{'probe': 'exact'}}).handle()\n"
        "except OperationFailed as failure:\n"
        "    refusal_report = {'provider_reached': False, 'refusal': failure.error.model_dump(mode='json')}\n"
        "else:\n"
        "    refusal_report = None",
    )


_READ_RESPONSE = execute_python_turn(
    "Read the completed response.",
    "response = await requested\n"
    "response_report = {'provider_reached': True, 'status_code': response['status_code']}\n"
    + return_expression("response_report"),
)


async def _submitted_completion(
    root: Path,
    completed: subprocess.CompletedProcess[bytes],
    observed: list[tuple[str, str, bytes]],
) -> RunOutcome:
    """The CLI states its creation receipt; the Run then ends on the Host."""

    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    receipt = TypeAdapter(JsonObject).validate_json(completed.stdout)
    creations = [
        body
        for method, path, body in observed
        if method == "POST" and path == "/api/v1/contexts"
    ]
    assert len(creations) == 1, observed
    submitted = ContextCreateRequest.model_validate_json(creations[0])
    # A permission-rule draft is not a creation field.
    assert "permissions" not in submitted.spec.model_dump(mode="json")
    report = await wait_for_store_outcome(
        root / "instance", ContextId(str(receipt["context_id"]))
    )
    assert report.status is RunOutcomeStatus.RETURNED, report
    return report


@pytest.mark.parametrize("option", ("--all-file", "--all-network", "--all-tool"))
async def test_retired_permission_flags_have_no_host_http_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    async with _served_cli_host(tmp_path, monkeypatch, ()) as (
        base_url,
        credential,
        observed,
    ):
        completed = await _run_cli(tmp_path, base_url, credential, (option,))
    assert completed.returncode == 2, completed.stderr.decode("utf-8")
    assert observed == []


async def test_exact_permission_draft_reaches_the_real_http_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft is not a creation field. Network on is not a leaving, so the
    endpoint is reached without a stored rule."""

    with WireRecordingOrigin() as origin:
        responses = (_request_program(origin.url("/page")), _READ_RESPONSE)
        async with _served_cli_host(tmp_path, monkeypatch, responses) as (
            base_url,
            credential,
            observed,
        ):
            completed = await _run_cli(tmp_path, base_url, credential, ())
            report = await _submitted_completion(tmp_path, completed, observed)
        output = TypeAdapter(JsonObject).validate_python(report.output)
        assert output == {"provider_reached": True, "status_code": 200}
        request = origin.only_request_for("/page")
        assert request.request_target == "/page?probe=exact"
        assert request.method == "GET"


async def test_exact_none_refuses_the_effect_with_its_structured_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The none-rule denial left with --permissions.

    The flag is unknown, so the CLI returns a usage error before host HTTP.
    A stored none-rule is not what denies network: network on is not a leaving.
    """

    async with _served_cli_host(tmp_path, monkeypatch, ()) as (
        base_url,
        credential,
        observed,
    ):
        completed = await _run_cli(
            tmp_path, base_url, credential, ("--permissions", "{}")
        )
    assert completed.returncode == 2, completed.stderr.decode("utf-8")
    assert observed == []


async def test_invalid_permission_draft_is_refused_before_host_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Draft validation left with the flag. The flag is unknown before the
    body is read."""

    async with _served_cli_host(tmp_path, monkeypatch, ()) as (
        base_url,
        credential,
        observed,
    ):
        completed = await _run_cli(
            tmp_path, base_url, credential, ("--permissions", '{"rules": []}')
        )
    assert completed.returncode == 2, completed.stderr.decode("utf-8")
    assert observed == []
