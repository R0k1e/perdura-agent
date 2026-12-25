"""A sandbox channel for child programs that speak no protocol."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import anyio
import pytest
from perdura.infra.runtime.sandbox.sandbox_channel import (
    SANDBOX_CONNECTED,
    SANDBOX_READY,
    AttachmentLimit,
    SandboxChannel,
)

type SandboxMessage = dict[str, Any]


def sent_message(parts: Sequence[bytes | memoryview]) -> SandboxMessage:
    """The message a sandbox queued on its writer, its attachments as bytes."""

    payload_size, _attached = struct.unpack_from(">QQ", parts[0])
    message = json.loads(bytes(parts[0])[16 : 16 + payload_size])
    if len(parts) > 1:
        message["attachments"] = [bytes(part) for part in parts[1:]]
    return message


class _ObservedReady(asyncio.Future[SandboxMessage]):
    """A READY that reports when the starting sandbox takes its payload."""

    on_read: Callable[[], None] | None = None

    def result(self) -> SandboxMessage:
        payload = super().result()
        if self.on_read is not None:
            self.on_read()
        return payload


class StandInChannel:
    """Holds the Host's real end open and answers in the child's place."""

    def __init__(
        self,
        *,
        connected: bool = True,
        ready: bool = True,
        ready_payload: SandboxMessage | None = None,
        responder: Callable[[SandboxMessage], SandboxMessage | None] | None = None,
    ) -> None:
        self.sent: list[SandboxMessage] = []
        self.opened = anyio.Event()
        self.is_open = False
        self.on_ready_read: Callable[[], None] | None = None
        self._connects = connected
        self._readies = connected and ready
        self._ready_payload = ready_payload or {"type": SANDBOX_READY}
        self._responder = responder
        self._sent_event = asyncio.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(SandboxChannel, "open", self._open)

    async def _open(
        self,
        endpoint: socket.socket,
        *,
        on_message: Callable[[SandboxMessage], None],
        on_end: Callable[[Exception | None], None],
        attachment_limits: Mapping[str, AttachmentLimit],
    ) -> StandInChannel:
        del on_end, attachment_limits
        self._endpoint = endpoint
        self.deliver = on_message
        loop = asyncio.get_running_loop()
        self.connected: asyncio.Future[SandboxMessage] = loop.create_future()
        self.ready = _ObservedReady(loop=loop)
        self.ready.on_read = self.on_ready_read
        if self._connects:
            self.connected.set_result({"type": SANDBOX_CONNECTED})
        if self._readies:
            self.ready.set_result(self._ready_payload)
        self.is_open = True
        self.opened.set()
        return self

    async def send(self, msg: SandboxMessage) -> None:
        self.sent.append(msg)
        self._sent_event.set()
        reply = None if self._responder is None else self._responder(msg)
        if reply is not None:
            self.deliver(reply)

    def close(self) -> None:
        self._endpoint.close()
        self.connected.cancel()
        self.ready.cancel()
        self.is_open = False

    def messages_of_type(self, message_type: str) -> list[SandboxMessage]:
        return [msg for msg in self.sent if msg.get("type") == message_type]

    async def wait_for_type(self, message_type: str) -> SandboxMessage:
        while not self.messages_of_type(message_type):
            self._sent_event.clear()
            await self._sent_event.wait()
        return self.messages_of_type(message_type)[0]


__all__ = ["SandboxMessage", "StandInChannel", "sent_message"]
