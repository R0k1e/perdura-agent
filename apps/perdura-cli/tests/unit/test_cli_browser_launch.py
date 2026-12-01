"""Behavior tests for the interactive `perdura start` browser launcher.

The launcher exists to fix a timing bug: the old installer opened the browser
unconditionally, so it raced ahead of the app and landed on a refused
connection or a not-yet-ready route. The contract under test is observable:
open the URL only after the local HTTP readiness route answers successfully.
"""

from __future__ import annotations

import http.server
import socket
import threading
from contextlib import closing

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.cli.browser_launch import (
    dashboard_url,
    launch_dashboard_when_ready,
)


def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_dashboard_url_targets_loopback_dashboard() -> None:
    assert dashboard_url(8123) == "http://127.0.0.1:8123/dashboard/ui"


class ReadyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/dashboard/ui":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<!doctype html><title>Perdura Dashboard</title>")

    def log_message(self, format: str, *args: object) -> None:
        return


def test_opens_dashboard_once_http_app_is_ready() -> None:
    opened: list[str] = []
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), ReadyHandler) as server:
        port = int(server.server_address[1])
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        thread = launch_dashboard_when_ready(
            port,
            sign_in_url=lambda: dashboard_url(port),
            opener=lambda url: bool(opened.append(url)) or True,
            timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            interval_seconds=0.02,
        )
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        server.shutdown()
        server_thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert not thread.is_alive()
    assert opened == [dashboard_url(port)]


def test_does_not_open_for_listener_without_http_readiness() -> None:
    opened: list[str] = []
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]

        thread = launch_dashboard_when_ready(
            port,
            sign_in_url=lambda: dashboard_url(port),
            opener=lambda url: bool(opened.append(url)) or True,
            timeout_seconds=0.25,
            interval_seconds=0.02,
        )
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert not thread.is_alive()
    assert opened == []


def test_does_not_open_when_listener_never_comes_up() -> None:
    opened: list[str] = []
    dead_port = _free_port()  # nothing is listening here

    thread = launch_dashboard_when_ready(
        dead_port,
        sign_in_url=lambda: dashboard_url(dead_port),
        opener=lambda url: bool(opened.append(url)) or True,
        timeout_seconds=0.25,
        interval_seconds=0.02,
    )
    thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert not thread.is_alive()
    assert opened == []


def test_headless_opener_failure_is_nonfatal_and_reports_dashboard_url() -> None:
    opened: list[str] = []
    messages: list[str] = []
    sink_id = logger.add(
        lambda message: messages.append(str(message)),
        format="{message}",
    )
    try:
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), ReadyHandler) as server:
            port = int(server.server_address[1])
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()

            thread = launch_dashboard_when_ready(
                port,
                sign_in_url=lambda: dashboard_url(port),
                opener=lambda url: bool(opened.append(url)),
                timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                interval_seconds=0.02,
            )
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            server.shutdown()
            server_thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        logger.remove(sink_id)

    assert not thread.is_alive()
    assert opened == [dashboard_url(port)]
    assert any(dashboard_url(port) in message for message in messages)
