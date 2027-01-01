"""An account that is reconnecting does not outlive or delay the stop of its Host.

Real Hosts run with accounts whose vendor is a loopback server. It refuses, so
the Host reconnects in the background. The stop then meets a wait for the next
attempt, or a connection the vendor has taken and does not answer.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.gateway_plugins import register_builtin_gateway_plugins_for_tests
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.plugin_dependency_install import run_real_host, seed_v014_account_store
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from perdura.abi.plugin.gateway import GatewayProfile, IMProviderSpec
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

# Every kind of account a person can set up, as the Plugin registry has it.
_ACCOUNTS = [
    spec
    for spec in register_builtin_gateway_plugins_for_tests().list_gateway_specs()
    if spec.setup_fields
]


_CONNECTIONS = "/ui-api/v1/plugins/im/connections"

# What an attempt that the stop cut off needs to reach the vendor's log.
_UNDER_WAY_SECONDS = 1.0


class _Vendor:
    """The one address all connections of an account go to."""

    def __init__(self) -> None:
        self.port = 0
        self.answered_by: int | None = None
        self.silent = False
        self.accepted = 0
        self.held = 0
        self.changed = asyncio.Condition()

    @asynccontextmanager
    async def listening(self) -> AsyncIterator[_Vendor]:
        server = await asyncio.start_server(self._take, "127.0.0.1", 0)
        self.port = int(server.sockets[0].getsockname()[1])
        async with server:
            yield self

    async def _take(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        async with self.changed:
            self.accepted += 1
            self.changed.notify_all()
        try:
            if self.answered_by is not None:
                await self._relay(reader, writer, self.answered_by)
            elif self.silent:
                await self._hold(reader)
        except OSError:
            pass
        finally:
            writer.close()

    async def _hold(self, reader: asyncio.StreamReader) -> None:
        async with self.changed:
            self.held += 1
            self.changed.notify_all()
        try:
            while await reader.read(4096):
                pass
        finally:
            async with self.changed:
                self.held -= 1
                self.changed.notify_all()

    async def _relay(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, port: int
    ) -> None:
        upstream, answers = await asyncio.open_connection("127.0.0.1", port)

        async def pump(
            source: asyncio.StreamReader, target: asyncio.StreamWriter
        ) -> None:
            while data := await source.read(65536):
                target.write(data)
                await target.drain()
            target.close()

        await asyncio.gather(pump(reader, answers), pump(upstream, writer))

    async def until_attempts(self, count: int) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with self.changed:
                await self.changed.wait_for(lambda: self.accepted >= count)

    async def until_held(self, count: int) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with self.changed:
                await self.changed.wait_for(lambda: self.held == count)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed mailbox setup; only the ports of two loopback servers are inserted.",
)
def _hold_the_mailbox(imap_port: int, smtp_port: int) -> str:
    return f"""await comms.email.setup.begin(
    name="default",
    scope="context",
    email_address="agent@example.test",
    imap_host="127.0.0.1",
    imap_port="{imap_port}",
    imap_security="none",
    smtp_host="127.0.0.1",
    smtp_port="{smtp_port}",
    smtp_security="none",
    username="agent@example.test",
    **{{"pass" + "word": "agent-passphrase"}})
account = await comms.email.connect(name="default")
await account.attach()
await me.dashboard.send("Attached.")"""


@asynccontextmanager
async def _instance_with(
    spec: IMProviderSpec, store: Path, vendor: _Vendor, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """An Instance that holds one account of this kind with `vendor`."""

    if spec.build_restored_adapter is not None:
        needed = [
            field
            for field in spec.setup_fields
            if field.required or field.system_written
        ]
        seed_v014_account_store(
            store,
            spec.platform,
            fields={
                field.key: str(store.parent / field.key)
                if field.key.endswith("_dir")
                else f"dummy-{field.key}"
                for field in needed
                if not field.secret
            },
            secrets={
                field.key: f"dummy-{field.key}" for field in needed if field.secret
            },
        )
        yield
        return
    with (
        AgentScript() as script,
        ScriptedIMAPServer(idle_silent=True, mailbox={}) as inbox,
        ScriptedSMTPServer() as outbox,
    ):
        vendor.answered_by = inbox.port
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Hold the mailbox", _hold_the_mailbox(vendor.port, outbox.port))
            await person.write(context, "Hold the mailbox")
            await person.allows(context, "Attached.", "always")
        vendor.answered_by = None
        yield


def _reached_through(vendor: _Vendor) -> dict[str, str]:
    """The environment of a Host for which `vendor` is the internet."""

    return {
        **{
            name: f"http://127.0.0.1:{vendor.port}"
            for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
        },
        "NO_PROXY": "127.0.0.1,localhost",
    }


@pytest.mark.parametrize("spec", _ACCOUNTS, ids=lambda spec: spec.platform)
async def test_an_account_that_waits_to_reconnect_makes_no_attempt_after_the_stop(
    spec: IMProviderSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Host still answers open requests then, so its accounts are not closed."""

    store = tmp_path / "instance"
    vendor = _Vendor()
    clock = ShutdownClock()
    async with vendor.listening(), _instance_with(spec, store, vendor, monkeypatch):
        for name, value in _reached_through(vendor).items():
            monkeypatch.setenv(name, value)
        started = vendor.accepted
        async with open_lane_host(store, shutdown_clock=clock):
            await vendor.until_attempts(started + 2)
            clock.mark()
            await anyio.sleep(_UNDER_WAY_SECONDS)
            attempts = vendor.accepted
            await anyio.sleep(SOURCE_RETRY_BACKOFF.delay(4))
            assert vendor.accepted == attempts
        assert vendor.accepted == attempts


@pytest.mark.parametrize("spec", _ACCOUNTS, ids=lambda spec: spec.platform)
async def test_a_stop_ends_a_connect_the_vendor_does_not_answer(
    spec: IMProviderSpec, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    vendor = _Vendor()
    async with (
        vendor.listening(),
        _instance_with(spec, store, vendor, monkeypatch),
        run_real_host(
            Path(sys.executable),
            store,
            find_links=tmp_path,
            browsers_path=tmp_path,
            extra_env=_reached_through(vendor),
        ) as host,
        httpx.AsyncClient() as client,
    ):
        started = vendor.accepted
        await host.wait_healthy(client)
        await vendor.until_attempts(started + 2)
        vendor.silent = True
        await vendor.until_held(1)

        attempts = vendor.accepted
        host.process.send_signal(signal.SIGTERM)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await host.process.wait()
        await vendor.until_held(0)
        log = host.read_log()
        assert vendor.accepted == attempts, log
        assert "fact commit failed" not in log, log


@pytest.mark.parametrize("killed", [False, True], ids=["stopped", "killed"])
async def test_the_next_host_shows_no_account_as_ready_before_it_connects(
    killed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    vendor = _Vendor()
    vendor.silent = True
    # WeChat accepts a connection without an answer and is ready at once.
    [spec] = [spec for spec in _ACCOUNTS if spec.platform == "weixin"]
    async with vendor.listening(), _instance_with(spec, store, vendor, monkeypatch):
        async with (
            run_real_host(
                Path(sys.executable),
                store,
                find_links=tmp_path,
                browsers_path=tmp_path,
                extra_env=_reached_through(vendor),
            ) as host,
            httpx.AsyncClient() as client,
        ):
            await host.wait_healthy(client)
            await vendor.until_held(1)
            answer = await client.get(
                f"{host.base_url}{_CONNECTIONS}", headers=host.headers()
            )
            assert [row["status"] for row in answer.json()] == ["ready"]
            if killed:
                host.process.kill()
            else:
                host.process.send_signal(signal.SIGTERM)
            await host.process.wait()
            assert "fact commit failed" not in host.read_log()

        async def not_yet(runtime: IMAdapterRuntime, profile: GatewayProfile) -> None:
            del runtime, profile

        monkeypatch.setattr(IMAdapterRuntime, "restore", not_yet)
        async with open_lane_host(store) as next_host:
            answer = await next_host.http.get(_CONNECTIONS)
            assert [row["status"] for row in answer.json()] == ["configured"]
