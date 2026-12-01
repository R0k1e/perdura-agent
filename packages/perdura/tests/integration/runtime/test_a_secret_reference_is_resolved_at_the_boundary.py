"""A secret reference reaches a Host effect only through a declared secret input.

Every case runs a real Host and a real sandbox. The Agent stores a secret and
passes the reference it gets back to a tool. The Host resolves the reference at
the boundary when the tool's contract declares that parameter as secret, and
refuses the call, running nothing, when it appears anywhere else. Only the
provider's own network endpoint is a double.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.json_narrowing import as_dict
from helpers.queued_inference import execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)
from helpers.wire_recording_origin import WireRecordingOrigin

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


def _telegram_setup(arguments: str) -> object:
    return execute_python_turn(
        "Storing a bot token and starting Telegram setup.",
        f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_BOT_TOKEN!r})
try:
    handle = await comms.telegram.setup.begin(name="main", scope="context", {arguments})
    state = await handle.get()
    outcome = {{"status": state["status"]}}
except BaseException as exc:
    outcome = {{"refused": type(exc).__name__}}
return outcome""",
    )


async def _run(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, program: object
) -> dict[str, object]:
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(program,),  # type: ignore[arg-type]
    ) as (client, _inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "a secret reference is resolved at the boundary",
                permissions=owned_context_permissions(),
            )
    return as_dict(run.output, description="the Step return")


async def test_a_collected_token_reaches_the_telegram_check_as_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telegram: _TelegramEndpoint
) -> None:
    outcome = await _run(
        tmp_path / "instance", monkeypatch, _telegram_setup("token=ref")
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
return outcome""",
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
            'handle = await web.request("GET", {url!r} + "?token=" + str(ref), '
            'headers={{"Authorization": ref}})\n    await handle.get()',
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
            "handle = await web.request(str(ref), {url!r})\n    await handle.get()",
        )

        assert outcome["refused"] is not None
        assert origin.requests_for("/get") == ()


_SHELL_PROGRAM = execute_python_turn(
    "Storing a secret and giving it to a command.",
    f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_BOT_TOKEN!r})
report = {{}}
try:
    session = await shell.new_session()
    done = await (
        await session.spawn(
            ["bash", "-c", 'printf "%s" "$API_TOKEN" | wc -c'],
            env={{"API_TOKEN": ref}},
        )
    ).get()
    report["length"] = str(done)
except BaseException as exc:
    report["length_error"] = type(exc).__name__ + ": " + str(exc)[:300]
try:
    await session.spawn(["echo", str(ref)])
    report["echo_refused"] = None
except BaseException as exc:
    report["echo_refused"] = type(exc).__name__
return report""",
)


async def test_a_secret_reference_in_a_shell_env_reaches_the_process_and_argv_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = await _run(tmp_path / "instance", monkeypatch, _SHELL_PROGRAM)

    assert str(len(_BOT_TOKEN)) in str(outcome.get("length")), outcome
    assert outcome["echo_refused"] is not None, outcome
