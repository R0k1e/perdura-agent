"""BrowserNetworkProxy._accept's client-disconnect log level.

Scenario: BROWSER-PROXY-NOISE-001.
"""

from __future__ import annotations

import socket
import struct
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import anyio
import pytest
from loguru import logger
from perdura.abi.execution.network import NetworkEgressPort
from perdura.plugins.builtin.browser.driver import BrowserNetworkProxy


def _proxy_address(proxy: BrowserNetworkProxy) -> tuple[str, int]:
    split = urlsplit(proxy.url)
    if split.hostname is None or split.port is None:
        raise ValueError(
            "test_browser_network_proxy_disconnect_logging.py:_proxy_address: "
            f"expected host and port; url={proxy.url!r}"
        )
    return split.hostname, split.port


def _reset_before_any_request_bytes(address: tuple[str, int]) -> None:
    """Connect, then hard-reset (RST) without sending a byte.

    Mirrors what a Playwright client does when a navigation is cancelled or a
    page/tab closes before the proxy read anything: the peer is simply gone.
    """
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(address)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    finally:
        client.close()


def _close_mid_request_line(address: tuple[str, int]) -> None:
    """Send one byte of a request line, then close cleanly with no `\\r\\n`.

    Not a hangup: the proxy has already committed to parsing a request and
    the peer vanished mid-protocol, which is the class of failure the log
    must still surface loudly.
    """
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(address)
        client.sendall(b"G")
    finally:
        client.close()


async def _wait_for_matching_record(
    records: list[object], substring: str, *, timeout_seconds: float = 2.0
) -> object:
    with anyio.fail_after(timeout_seconds):
        while True:
            for message in records:
                if substring in message.record["message"]:
                    return message
            await anyio.sleep(0.01)


@pytest.mark.asyncio
async def test_benign_client_reset_before_any_request_bytes_logs_at_debug() -> None:
    proxy = BrowserNetworkProxy(
        MagicMock(spec=NetworkEgressPort), browser_id="test-browser-reset"
    )
    await proxy.open()
    records: list[object] = []
    sink_id = logger.add(records.append, level=0)
    try:
        address = _proxy_address(proxy)
        _reset_before_any_request_bytes(address)
        matched = await _wait_for_matching_record(
            records, "Browser proxy connection failed"
        )
    finally:
        logger.remove(sink_id)
        await proxy.close()

    assert matched.record["level"].name == "DEBUG"
    assert "test-browser-reset" in matched.record["message"]
    assert not any(
        "Browser proxy connection failed" in message.record["message"]
        and message.record["level"].name == "WARNING"
        for message in records
    )


@pytest.mark.asyncio
async def test_a_malformed_request_head_still_logs_at_warning() -> None:
    proxy = BrowserNetworkProxy(
        MagicMock(spec=NetworkEgressPort), browser_id="test-browser-malformed"
    )
    await proxy.open()
    records: list[object] = []
    sink_id = logger.add(records.append, level=0)
    try:
        address = _proxy_address(proxy)
        _close_mid_request_line(address)
        matched = await _wait_for_matching_record(
            records, "Browser proxy connection failed"
        )
    finally:
        logger.remove(sink_id)
        await proxy.close()

    assert matched.record["level"].name == "WARNING"
    assert "test-browser-malformed" in matched.record["message"]
