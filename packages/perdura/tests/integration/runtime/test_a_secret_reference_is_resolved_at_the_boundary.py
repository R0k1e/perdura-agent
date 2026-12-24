"""A secret reference reaches a Host effect only through a declared secret input.

Every case runs a real Host and a real sandbox. The Agent stores a secret and
passes the reference it gets back to a tool. The Host resolves the reference at
the boundary when the tool's contract declares that parameter as secret, and
refuses the call, running nothing, when it appears anywhere else. Only the
provider's own network endpoint is a double.
"""

from __future__ import annotations

import ast
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.host_context_observation import parked
from helpers.http_app import read_test_context_state
from helpers.json_narrowing import as_dict
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.secrets"),
]

_BOT_TOKEN = "777:boundary-bot-token"  # pragma: allowlist secret
_SECRET_NAME = "collected_bot_token"  # pragma: allowlist secret


class _TelegramEndpoint:
    """The Telegram Bot API the setup connectivity check calls."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200, json={"ok": True, "result": {"id": 4242, "username": "boundary_bot"}}
        )

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> _TelegramEndpoint:
    endpoint = _TelegramEndpoint()

    def client(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handle))

    monkeypatch.setattr(
        builtin_plugin_module("telegram", "adapter"), "host_configured_client", client
    )
    return endpoint


# A completed setup settles its CodeRun after the inference that started it
# ended; the inference that settlement wakes ends on this reply.
_SETUP_READ = "Telegram is set up."


def _telegram_setup(arguments: str) -> object:
    return execute_python_turn(
        "Storing a bot token and starting Telegram setup.",
        f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_BOT_TOKEN!r})
try:
    handle = comms.telegram.setup.begin(name="main", scope="context", {arguments})
    state = await handle
    outcome = {{"status": state["status"]}}
except BaseException as exc:
    outcome = {{"refused": type(exc).__name__}}
{return_expression("outcome")}""",
    )


async def _run(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    program: object,
    *after: object,
) -> dict[str, object]:
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(program, *after),  # type: ignore[arg-type]
    ) as (client, _inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "a secret reference is resolved at the boundary",
                permissions=owned_context_permissions(),
            )
            # A setup can settle its CodeRun after the inference that ran it
            # ended; its value is read once the Context has nothing running.
            while True:
                state = await read_test_context_state(
                    store_root, ContextId(run.context_id)
                )
                values = [
                    item.value_excerpt
                    for item in state.code_runs.settled
                    if item.outcome is CodeRunOutcome.SUCCEEDED
                    and item.value_excerpt is not None
                ]
                if values and parked(state):
                    break
                await anyio.sleep(0.1)
    return as_dict(ast.literal_eval(values[-1]), description="the final CodeRun value")


async def test_a_collected_token_reaches_the_telegram_check_as_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telegram: _TelegramEndpoint
) -> None:
    outcome = await _run(
        tmp_path / "instance", monkeypatch, _telegram_setup("token=ref"), _SETUP_READ
    )

    assert telegram.paths[0] == f"/bot{_BOT_TOKEN}/getMe"
    assert all(path.startswith(f"/bot{_BOT_TOKEN}/") for path in telegram.paths)
    assert "refused" not in outcome


async def test_a_literal_token_is_used_as_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telegram: _TelegramEndpoint
) -> None:
    outcome = await _run(
        tmp_path / "instance",
        monkeypatch,
        _telegram_setup('token="123:ABC"'),
        _SETUP_READ,
    )

    assert telegram.paths[0] == "/bot123:ABC/getMe", outcome


async def test_a_reference_in_an_undeclared_setup_field_is_refused_and_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telegram: _TelegramEndpoint
) -> None:
    outcome = await _run(
        tmp_path / "instance",
        monkeypatch,
        _telegram_setup('token="123:ABC", poll_timeout=str(ref)'),
    )

    assert "refused" in outcome
    assert telegram.requests == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one loopback web call with repr-quoted origin URL and a stored secret reference; no process or package operation is generated.",
)
def _web_turn(origin: WireRecordingOrigin, call: str):
    return execute_python_turn(
        "Storing a secret and calling the origin with it.",
        f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_BOT_TOKEN!r})
try:
    {call.format(url=origin.url("/get"))}
    outcome = {{"refused": None}}
except BaseException as exc:
    outcome = {{"refused": type(exc).__name__}}
{return_expression("outcome")}""",
    )


async def _web_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: WireRecordingOrigin,
    call: str,
) -> dict[str, object]:
    return await _run(tmp_path / "instance", monkeypatch, _web_turn(origin, call))


async def test_a_secret_reference_in_a_web_header_and_url_reaches_the_origin_as_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with WireRecordingOrigin() as origin:
        outcome = await _web_run(
            tmp_path,
            monkeypatch,
            origin,
            'handle = web.request("GET", {url!r} + "?token=" + str(ref), '
            'headers={{"Authorization": ref}})\n    await handle',
        )
        received = origin.only_request_for("/get")

    assert outcome == {"refused": None}
    assert ("authorization", _BOT_TOKEN) in received.headers
    assert received.request_target == f"/get?token={quote(_BOT_TOKEN, safe='')}"


async def test_a_secret_reference_in_the_web_method_is_refused_and_nothing_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with WireRecordingOrigin() as origin:
        outcome = await _web_run(
            tmp_path,
            monkeypatch,
            origin,
            "handle = web.request(str(ref), {url!r})\n    await handle",
        )

        assert outcome["refused"] is not None
        assert origin.requests_for("/get") == ()


_SHELL_PROGRAM = execute_python_turn(
    "Storing a secret and giving it to a command.",
    f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_BOT_TOKEN!r})
report = {{}}
try:
    session = await shell.new_session()
    done = await session.spawn(
        ["bash", "-c", 'printf "%s" "$API_TOKEN" | wc -c'],
        env={{"API_TOKEN": ref}},
    )
    report["length"] = str(done)
except BaseException as exc:
    report["length_error"] = type(exc).__name__ + ": " + str(exc)[:300]
try:
    await session.spawn(["echo", str(ref)])
    report["echo_refused"] = None
except BaseException as exc:
    report["echo_refused"] = type(exc).__name__
{return_expression("report")}""",
)


async def test_a_secret_reference_in_a_shell_env_reaches_the_process_and_argv_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = await _run(tmp_path / "instance", monkeypatch, _SHELL_PROGRAM)

    assert str(len(_BOT_TOKEN)) in str(outcome.get("length")), outcome
    assert outcome["echo_refused"] is not None, outcome
