"""A cancelled connect ends at once, however far its server let it come.

The server may accept TCP and never greet, or never accept at all. The worker
thread then blocks in ``smtplib``, ``imaplib`` or the dial, and only closing
its socket ends it before the connect deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager

import anyio
import pytest
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from perdura.abi.execution.network import (
    NetworkByteStream,
    NetworkDestinationRequirement,
)
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter

pytestmark = pytest.mark.anyio


def _adapter(
    smtp_port: int,
    imap_port: int,
    egress: HostConfiguredEgressFactory = host_configured_egress,
) -> StandardEmailAdapter:
    return StandardEmailAdapter(
        egress=egress,
        email_address="sender@example.com",
        smtp_host="127.0.0.1",
        smtp_port=smtp_port,
        imap_host="127.0.0.1",
        imap_port=imap_port,
        username="sender@example.com",
        password="test-password",  # pragma: allowlist secret
        smtp_security=EmailSecurity.NONE,
        imap_security=EmailSecurity.NONE,
        watch_folders=lambda: ("INBOX",),
        queue_config=IngressQueuesConfig().email,
    )


async def _cancel_ends(
    adapter: StandardEmailAdapter, reached: Callable[[], AbstractAsyncContextManager]
) -> None:
    connecting = asyncio.create_task(adapter.connect())
    async with reached():
        connecting.cancel()
        # Half the deadline: what ended the worker was not its read timeout.
        with anyio.fail_after(adapter.connect_timeout_seconds / 2):
            await asyncio.wait([connecting])
    assert connecting.cancelled()


@pytest.mark.parametrize("silent", ["smtp", "imap"])
async def test_a_cancel_closes_the_connection_of_a_server_that_never_greets(
    silent: str,
) -> None:
    with (
        ScriptedSMTPServer(hold_greeting=silent == "smtp") as smtp,
        ScriptedIMAPServer(hold_greeting=silent == "imap") as imap,
    ):
        server = smtp if silent == "smtp" else imap

        @contextlib.asynccontextmanager
        async def reached() -> AsyncIterator[None]:
            await server.until(
                lambda: server.accepted_connections == 1, what="the connection"
            )
            yield

        await _cancel_ends(_adapter(smtp.port, imap.port), reached)
        server.release_greeting()
        await server.until(
            lambda: server.closed_connections == 1, what="the closed connection"
        )


async def test_a_cancel_ends_a_dial_that_nothing_answers() -> None:
    dialled = threading.Event()

    class _SilentEgress:
        def __init__(self, real: HostConfiguredEgressPort) -> None:
            self.endpoint, self.policy = real.endpoint, real.policy

        @contextlib.asynccontextmanager
        async def open_tcp(
            self, destination: NetworkDestinationRequirement
        ) -> AsyncIterator[NetworkByteStream]:
            del destination
            dialled.set()
            # The Host's own dial gives up at the connect timeout.
            with anyio.fail_after(self.policy.connect_timeout_seconds):
                await anyio.sleep_forever()
            raise AssertionError("nothing answers this dial")
            yield

    @contextlib.asynccontextmanager
    async def reached() -> AsyncIterator[None]:
        assert await asyncio.to_thread(dialled.wait, 10)
        yield

    await _cancel_ends(
        _adapter(
            1, 1, lambda endpoint: _SilentEgress(host_configured_egress(endpoint))
        ),
        reached,
    )
