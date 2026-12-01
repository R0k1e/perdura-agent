"""Background owners expose failure and join work before releasing dependencies."""

from __future__ import annotations

import asyncio
import sys

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.process.process_broker import ProcessBroker, ProcessBrokerLost
from perdura.infra.process.protocol import (
    ManagedProcessKind,
    ProcessStreamMode,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.telegram import adapter as telegram_module
from perdura.plugins.gateway.common.typing_heartbeat import TypingHeartbeat

pytestmark = pytest.mark.contract_family("runtime.shell")


@pytest.mark.asyncio
async def test_telegram_disconnect_joins_typing_before_closing_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("sendChatAction"):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                finished.set()
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "id": 123456,
                    "is_bot": True,
                    "first_name": "Test bot",
                    "username": "test",
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(telegram_module, "host_configured_client", lambda *args: client)
    adapter = telegram_module.TelegramAdapter(
        token="test", egress=host_configured_egress
    )
    await adapter.connect()
    assert adapter.permission_identity.principal == "123456"
    adapter.begin_typing("chat")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await entered.wait()
        await adapter.disconnect()
    assert finished.is_set()


@pytest.mark.asyncio
async def test_stopping_a_typing_heartbeat_joins_its_action() -> None:
    entered = asyncio.Event()
    finalized = asyncio.Event()

    async def action(chat_id: str) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finalized.set()

    heartbeat = TypingHeartbeat(action)
    heartbeat.touch("chat")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await entered.wait()
        await heartbeat.stop("chat")
    assert finalized.is_set()


@pytest.mark.asyncio
async def test_a_broker_output_failure_reaches_its_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = asyncio.create_subprocess_exec
    faulting_broker = """
import asyncio
from perdura.infra.process import broker_server
read = asyncio.StreamReader.read
async def fail_output(reader, count=-1):
    data = await read(reader, count)
    if data:
        raise OSError("output channel failed")
    return data
asyncio.StreamReader.read = fail_output
broker_server.main()
"""

    async def launch_with_output_failure(
        program: str,
        *args: str,
        stdin: int,
        stdout: int,
        stderr: int,
        start_new_session: bool,
        pass_fds: tuple[int, ...],
        limit: int,
    ) -> asyncio.subprocess.Process:
        assert args[:2] == ("-m", "perdura.infra.process.broker_server")
        return await launch(
            program,
            "-c",
            faulting_broker,
            *args[2:],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=start_new_session,
            pass_fds=pass_fds,
            limit=limit,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch_with_output_failure)
    async with ProcessBroker.running() as broker:
        child = await broker.spawn(
            (
                sys.executable,
                "-c",
                "import signal; print('output', flush=True); signal.pause()",
            ),
            process_kind=ManagedProcessKind.PROBE,
            cwd=None,
            env=subprocess_environment(),
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.PIPE,
            stderr=ProcessStreamMode.DEVNULL,
            new_session=True,
            inherited_descriptors=(),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            with pytest.raises(ProcessBrokerLost):
                await child.exited
