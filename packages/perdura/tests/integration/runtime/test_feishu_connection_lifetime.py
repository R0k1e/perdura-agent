"""Factory-created Feishu transports own their connection and acceptance lifetimes."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import traceback
import urllib.parse
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from lark_oapi.ws.enum import FrameType, MessageType
from lark_oapi.ws.pb.pbbp2_pb2 import Frame
from loguru import logger
from perdura.abi.plugin.gateway import (
    GatewayStartupAdapterContext,
    IMAdapter,
    IngressQueuesConfig,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu import adapter as feishu
from perdura.plugins.builtin.feishu.live_adapter import build_startup_adapter


class _Response:
    data = SimpleNamespace(name="Team", user=SimpleNamespace(name="Alice"))

    def success(self) -> bool:
        return True


class _Resource:
    def __init__(self, origin: _Origin) -> None:
        self.origin = origin

    def get(self, request: object) -> _Response:
        if self.origin.hold_lookup:
            self.origin.host_loop.call_soon_threadsafe(self.origin.lookup_entered.set)
            if not self.origin.lookup_release.wait(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            ):
                raise TimeoutError("lookup release was not signalled")
        return _Response()


class _ClientBuilder:
    def __init__(self, origin: _Origin) -> None:
        self.origin = origin

    def app_id(self, value: str) -> _ClientBuilder:
        return self

    def app_secret(self, value: str) -> _ClientBuilder:
        return self

    def timeout(self, value: float) -> _ClientBuilder:
        return self

    def log_level(self, value: object) -> _ClientBuilder:
        return self

    def build(self) -> SimpleNamespace:
        return SimpleNamespace(
            config=SimpleNamespace(domain="https://open.feishu.cn"),
            im=SimpleNamespace(v1=SimpleNamespace(chat=_Resource(self.origin))),
            contact=SimpleNamespace(v3=SimpleNamespace(user=_Resource(self.origin))),
        )


class _Socket:
    def __init__(self, origin: _Origin) -> None:
        self.origin = origin
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.frames: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def recv(self) -> bytes:
        frame = await self.frames.get()
        if frame is None:
            raise OSError("socket closed")
        return frame

    async def send(self, payload: bytes) -> None:
        return None

    async def close(self) -> None:
        if self.origin.close_failure is not None:
            raise self.origin.close_failure
        self.closed = True
        self.frames.put_nowait(None)


@dataclass
class _Connection:
    module: ModuleType
    client: object
    handler: Any
    socket: _Socket | None = None

    def message(self, message_id: str, text: str) -> None:
        """Feishu sends one message; the SDK delivers it on its own thread."""

        frame = Frame(SeqID=1, LogID=1, service=1, method=FrameType.DATA.value)
        for key, value in {
            "type": MessageType.EVENT.value,
            "message_id": message_id,
            "trace_id": "trace",
            "sum": "1",
            "seq": "0",
        }.items():
            header = frame.headers.add()
            header.key, header.value = key, value
        frame.payload = _message_event(message_id, text)
        socket = self.socket
        assert socket is not None, "the connection has no socket yet"
        socket.loop.call_soon_threadsafe(
            socket.frames.put_nowait, frame.SerializeToString()
        )


def _message_event(message_id: str, text: str) -> bytes:
    return json.dumps(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "sender"}},
                "message": {
                    "message_id": message_id,
                    "chat_id": "chat",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                },
            },
        }
    ).encode()


class _Origin:
    def __init__(self) -> None:
        self.host_loop = asyncio.get_running_loop()
        self.connections: list[_Connection] = []
        self.sockets: list[_Socket] = []
        self.entered = asyncio.Event()
        self.handshake_cancelled = asyncio.Event()
        self.hold_handshake = False
        self.failure: Exception | None = None
        self.close_failure: Exception | None = None
        self.hold_lookup = False
        self.lookup_entered = asyncio.Event()
        self.lookup_release = threading.Event()
        self.defer_idle_wait = False
        self.handshake_finished = asyncio.Event()
        self.allow_idle_wait = threading.Event()
        self.hold_failed_startup_gap = False
        self.failed_startup_thread: threading.Thread | None = None
        self.startup_join_started = threading.Event()
        self.startup_join_entered = asyncio.Event()
        self.failed_startup_gap_entered = asyncio.Event()
        self.failed_reconnect_entered = asyncio.Event()

    async def connect(self, url: str, **options: object) -> _Socket:
        self.host_loop.call_soon_threadsafe(self.entered.set)
        if self.failure is not None:
            raise self.failure
        if self.hold_handshake:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.host_loop.call_soon_threadsafe(self.handshake_cancelled.set)
                raise
        socket = _Socket(self)
        self.sockets.append(socket)
        return socket


@pytest.fixture
async def origin(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Origin]:
    origin = _Origin()
    load_module = feishu.load_websocket_client_module

    def load() -> ModuleType:
        module = load_module()
        sdk_client = module.Client

        class Client(sdk_client):
            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)
                origin.connections.append(
                    _Connection(module, self, kwargs["event_handler"])
                )
                self.on_reconnecting = lambda: origin.host_loop.call_soon_threadsafe(
                    origin.failed_reconnect_entered.set
                )

            def _get_conn_url(self) -> str:
                return "ws://feishu.test/socket?device_id=device&service_id=1"

            def start(self) -> None:
                loop = module.loop
                if origin.hold_failed_startup_gap:
                    # Publish the exact SDK thread before the handshake can
                    # report failure and the Host can enter its join.
                    origin.failed_startup_thread = threading.current_thread()
                run = loop.run_until_complete
                first = True

                def controlled(awaitable):
                    nonlocal first
                    initial = first
                    first = False
                    try:
                        result = run(awaitable)
                    except OSError:
                        if initial and origin.hold_failed_startup_gap:
                            # The failure hook can wake Host cleanup before
                            # run_until_complete returns. Hold the SDK here
                            # until that cleanup has entered its actual join,
                            # then acknowledge the gap from the running loop.
                            if not origin.startup_join_started.wait(
                                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                            ):
                                raise TimeoutError(
                                    "startup join was not entered"
                                ) from None
                            loop.call_soon(
                                origin.host_loop.call_soon_threadsafe,
                                origin.failed_startup_gap_entered.set,
                            )
                            loop.run_forever()
                        raise
                    if initial and origin.defer_idle_wait:
                        origin.host_loop.call_soon_threadsafe(
                            origin.handshake_finished.set
                        )
                        if not origin.allow_idle_wait.wait(
                            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ):
                            raise TimeoutError("SDK idle wait was not released")
                        loop.call_soon(loop.stop)
                        loop.run_forever()
                    return result

                loop.run_until_complete = controlled
                try:
                    super().start()
                finally:
                    loop.run_until_complete = run

        module.Client = Client

        async def connect(url: str, **options: object) -> _Socket:
            socket = await origin.connect(url, **options)
            for connection in origin.connections:
                if connection.module is module:
                    connection.socket = socket
            return socket

        module.websockets = SimpleNamespace(connect=connect)
        return module

    async def identity(config: object) -> SimpleNamespace:
        return SimpleNamespace(open_id="bot", name="Perdura bot")

    join = threading.Thread.join

    def join_owned_thread(
        thread: threading.Thread, timeout: float | None = None
    ) -> None:
        if thread is origin.failed_startup_thread:
            origin.startup_join_started.set()
            origin.host_loop.call_soon_threadsafe(origin.startup_join_entered.set)
        join(thread, timeout)

    monkeypatch.setattr(feishu, "load_websocket_client_module", load)
    monkeypatch.setattr(feishu, "fetch_bot_identity", identity)
    monkeypatch.setattr(feishu.lark.Client, "builder", lambda: _ClientBuilder(origin))
    monkeypatch.setattr(threading.Thread, "join", join_owned_thread)
    yield origin
    # Also release the old implementation's leaked threads after a red run.
    for connection in origin.connections:
        loop = getattr(connection.module, "loop", None)
        if loop is not None and not loop.is_closed():

            def cancel_tasks(loop: asyncio.AbstractEventLoop = loop) -> None:
                for task in asyncio.all_tasks(loop):
                    task.cancel()

            loop.call_soon_threadsafe(cancel_tasks)
    origin.lookup_release.set()
    origin.allow_idle_wait.set()
    origin.startup_join_started.set()


def _adapter() -> IMAdapter:
    return build_startup_adapter(
        {"app_id": "test-app", "app_secret": "test-secret"},
        GatewayStartupAdapterContext(
            public_base_url="", ingress_queues=IngressQueuesConfig()
        ),
        egress=host_configured_egress,
    )


async def test_disconnect_releases_the_sdk_transport_before_reconnecting(
    origin: _Origin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable_dependency_lookup(name: str) -> None:
        raise AssertionError(
            f"A running adapter requested a new dependency lookup: {name}"
        )

    adapter = _adapter()
    await adapter.connect()
    # The first connection resolves the websocket dependency.
    # A connected adapter must not look one up again.
    monkeypatch.setattr(importlib.util, "find_spec", unavailable_dependency_lookup)
    old = origin.connections[0]
    socket = origin.sockets[0]
    try:
        await adapter.disconnect()
        assert socket.closed
        assert socket.loop.is_closed()

        await adapter.connect()
        # Its thread has ended, so only a callback kept from it could deliver.
        await anyio.to_thread.run_sync(
            old.handler.do_without_validation, _message_event("old-event", "stale")
        )
        origin.connections[1].message("current-event", "current")
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert event.text == "current"
    finally:
        await adapter.disconnect()


async def test_factory_instances_accept_independently_and_replay_across_reconnect(
    origin: _Origin,
) -> None:
    first, second = _adapter(), _adapter()
    await first.connect()
    await second.connect()
    try:
        origin.connections[0].message("shared-event", "first")
        origin.connections[1].message("shared-event", "second")
        event_first = await asyncio.wait_for(
            anext(first.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        event_second = await asyncio.wait_for(
            anext(second.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert (event_first.text, event_second.text) == ("first", "second")
        await first.acknowledge(event_first)
        await second.acknowledge(event_second)

        await first.disconnect()
        await first.connect()
        origin.connections[2].message("shared-event", "redelivered")
        after_reconnect = await asyncio.wait_for(
            anext(first.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert after_reconnect.text == "redelivered"
        await first.acknowledge(after_reconnect)
    finally:
        await first.disconnect()
        await second.disconnect()


async def test_cancelled_startup_releases_its_private_loop(origin: _Origin) -> None:
    origin.hold_handshake = True
    adapter = _adapter()
    connecting = asyncio.create_task(adapter.connect())
    await asyncio.wait_for(
        origin.entered.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    connecting.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await connecting
        assert origin.connections[0].module.loop.is_closed()
        assert origin.handshake_cancelled.is_set()
    finally:
        await adapter.disconnect()


async def test_failed_startup_releases_resources_and_a_later_connect_retries(
    origin: _Origin,
) -> None:
    origin.failure = OSError("handshake refused")
    adapter = _adapter()
    with pytest.raises(feishu.FeiShuWebSocketStartupFailure, match="handshake refused"):
        await adapter.connect()
    assert origin.connections[0].module.loop.is_closed()

    origin.failure = None
    try:
        await adapter.connect()
        origin.connections[1].message("retry-ready", "retry works")
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert event.text == "retry works"
    finally:
        await adapter.disconnect()


async def test_failed_startup_cannot_restart_after_stop_was_delivered(
    origin: _Origin,
) -> None:
    origin.failure = OSError("handshake refused")
    origin.hold_failed_startup_gap = True
    adapter = _adapter()
    connecting = asyncio.create_task(adapter.connect())
    reconnecting = asyncio.create_task(origin.failed_reconnect_entered.wait())
    gap_released = False
    try:
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await origin.startup_join_entered.wait()
            await origin.failed_startup_gap_entered.wait()
        loop = origin.connections[0].module.loop
        # Host stop was queued before entering the join. The SDK loop
        # acknowledged the gap after that callback, so releasing the gap
        # makes the SDK create its next task only after stop was delivered.
        loop.call_soon_threadsafe(loop.stop)
        gap_released = True
        completed, _ = await asyncio.wait(
            (connecting,), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert connecting in completed, "startup cleanup did not join the stopped SDK"
        with pytest.raises(
            feishu.FeiShuWebSocketStartupFailure, match="handshake refused"
        ):
            await connecting
        assert loop.is_closed()
        assert not origin.failed_reconnect_entered.is_set()
    finally:
        if not connecting.done():
            loop = origin.connections[0].module.loop
            if not gap_released:
                origin.startup_join_started.set()
                loop.call_soon_threadsafe(loop.stop)
            await asyncio.wait(
                (connecting, reconnecting),
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )

            def cancel_sdk_work() -> None:
                for task in asyncio.all_tasks(loop):
                    task.cancel()

            if not connecting.done():
                loop.call_soon_threadsafe(cancel_sdk_work)
                completed, _ = await asyncio.wait(
                    (connecting,), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                assert connecting in completed, "test cleanup did not release the SDK"
            if not connecting.cancelled():
                connecting.exception()
        reconnecting.cancel()
        await asyncio.gather(reconnecting, return_exceptions=True)
        await adapter.disconnect()


async def test_disconnect_joins_an_admitted_startup_before_replacement(
    origin: _Origin,
) -> None:
    origin.hold_handshake = True
    adapter = _adapter()
    connecting = asyncio.create_task(adapter.connect())
    await asyncio.wait_for(
        origin.entered.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    await adapter.disconnect()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    assert origin.connections[0].module.loop.is_closed()

    origin.hold_handshake = False
    try:
        await adapter.connect()
        origin.connections[1].message("replacement", "replacement works")
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert event.text == "replacement works"
    finally:
        await adapter.disconnect()


async def test_disconnect_drains_an_admitted_provider_lookup(origin: _Origin) -> None:
    origin.hold_lookup = True
    adapter = _adapter()
    await adapter.connect()
    origin.connections[0].message("held-lookup", "old")
    await asyncio.wait_for(
        origin.lookup_entered.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    disconnecting = asyncio.create_task(adapter.disconnect())
    # The callback is already inside a real worker. Let the stop request reach
    # the Host before releasing the provider; replacement must join that work.
    stopped = asyncio.Event()
    asyncio.get_running_loop().call_soon(stopped.set)
    await stopped.wait()
    try:
        assert not disconnecting.done()
    finally:
        origin.lookup_release.set()
        await disconnecting
    origin.hold_lookup = False
    try:
        await adapter.connect()
        origin.connections[1].message("lookup-replacement", "new")
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert event.text == "new"
    finally:
        await adapter.disconnect()


async def test_a_message_sent_during_a_callback_is_delivered_after_it(
    origin: _Origin,
) -> None:
    origin.hold_lookup = True
    adapter = _adapter()
    await adapter.connect()
    try:
        origin.connections[0].message("first", "one")
        origin.connections[0].message("second", "two")
        await asyncio.wait_for(
            origin.lookup_entered.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        origin.lookup_release.set()
        for text in ("one", "two"):
            event = await asyncio.wait_for(
                anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert event.text == text
            await adapter.acknowledge(event)
    finally:
        origin.lookup_release.set()
        await adapter.disconnect()


async def test_a_stop_before_the_sdk_idle_wait_cannot_be_lost(origin: _Origin) -> None:
    origin.defer_idle_wait = True
    adapter = _adapter()
    await adapter.connect()
    await asyncio.wait_for(
        origin.handshake_finished.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    disconnecting = asyncio.create_task(adapter.disconnect())
    stop_admitted = asyncio.Event()
    asyncio.get_running_loop().call_soon(stop_admitted.set)
    await stop_admitted.wait()
    origin.allow_idle_wait.set()
    await disconnecting
    assert origin.sockets[0].closed
    assert origin.sockets[0].loop.is_closed()


async def test_a_provider_close_failure_is_reported_after_the_loop_is_released(
    origin: _Origin,
) -> None:
    adapter = _adapter()
    await adapter.connect()
    origin.close_failure = OSError("close refused")
    with pytest.raises(OSError, match="close refused"):
        await adapter.disconnect()
    assert origin.sockets[0].loop.is_closed()


async def test_websocket_thread_failure_logs_masked_traceback_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_secret = "PDR_FS_WS_SECRET:a/b+c=91"  # pragma: allowlist secret
    encrypt_key = "PDR_FS_ENC_KEY_92"  # pragma: allowlist secret
    verify_token = "PDR_FS_VER_TOK_93"  # pragma: allowlist secret
    encoded_secret = urllib.parse.quote(app_secret, safe="")

    def _boom_inner() -> None:
        raise ValueError(f"cause carried {encrypt_key} and {encoded_secret}")

    def _boom_outer() -> None:
        try:
            _boom_inner()
        except ValueError as err:
            raise RuntimeError(
                f"ws crash with {app_secret} and {verify_token}"
            ) from err

    class _CrashingWsClient:
        def __init__(self, app_id: str, secret: str, event_handler: object) -> None:
            del app_id, secret, event_handler

        def start(self) -> None:
            _boom_outer()

        async def _disconnect(self) -> None:
            return None

    fake_ws_module = SimpleNamespace(Client=_CrashingWsClient, loop=None)

    async def no_identity(config: object) -> None:
        return None

    monkeypatch.setattr(feishu, "load_websocket_client_module", lambda: fake_ws_module)
    monkeypatch.setattr(feishu, "fetch_bot_identity", no_identity)

    captured: list[tuple[str, object]] = []
    sink_id = logger.add(
        lambda message: captured.append((str(message), message.record["exception"])),
        level="CRITICAL",
    )
    adapter = feishu.FeiShuAdapter(
        app_id="cli_ws_tb",
        app_secret=app_secret,
        encrypt_key=encrypt_key,
        verification_token=verify_token,
        egress=host_configured_egress,
    )
    try:
        with pytest.raises(feishu.FeiShuWebSocketStartupFailure) as raised:
            await adapter.connect()
    finally:
        logger.remove(sink_id)
        await adapter.disconnect()

    assert captured, "expected a CRITICAL log entry for the failed websocket thread"
    log_text = "\n".join(text for text, _exc in captured)
    assert "Traceback (most recent call last):" in log_text
    assert "_boom_outer" in log_text
    assert "_boom_inner" in log_text
    assert all(exc is None for _text, exc in captured)
    raised_tb = "".join(traceback.format_exception(raised.value))
    for secret in (app_secret, encoded_secret, encrypt_key, verify_token):
        assert secret not in log_text
        assert secret not in raised_tb
