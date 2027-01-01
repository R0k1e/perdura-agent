"""The sign-in link and the browser come when the Host is ready, not before."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura import __main__ as cli_entrypoint
from perdura.bootstrap.http_server import HostServed
from perdura.cli.browser_launch import dashboard_url, launch_dashboard
from perdura.cli.composition import serve_host


def test_dashboard_url_targets_loopback_dashboard() -> None:
    assert dashboard_url(8123) == "http://127.0.0.1:8123/dashboard/ui"


def test_opens_the_sign_in_link() -> None:
    opened: list[str] = []

    thread = launch_dashboard(
        8123,
        sign_in_url=lambda: f"{dashboard_url(8123)}#code=one",
        opener=lambda url: bool(opened.append(url)) or True,
    )
    thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert not thread.is_alive()
    assert opened == [f"{dashboard_url(8123)}#code=one"]


def test_headless_opener_failure_is_nonfatal_and_reports_dashboard_url() -> None:
    opened: list[str] = []
    messages: list[str] = []
    sink_id = logger.add(
        lambda message: messages.append(str(message)),
        format="{message}",
    )
    try:
        thread = launch_dashboard(
            8123,
            sign_in_url=lambda: dashboard_url(8123),
            opener=lambda url: bool(opened.append(url)),
        )
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        logger.remove(sink_id)

    assert not thread.is_alive()
    assert opened == [dashboard_url(8123)]
    assert any(dashboard_url(8123) in message for message in messages)


@pytest.mark.parametrize("becomes_ready", [True, False])
def test_the_link_waits_for_the_host_to_be_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, becomes_ready: bool
) -> None:
    launched: list[int] = []
    monkeypatch.setattr(serve_host, "install_faulthandler", lambda: None)
    monkeypatch.setattr(serve_host, "installed_dashboard_issue", lambda: None)
    monkeypatch.setattr(
        serve_host,
        "launch_dashboard",
        lambda port, **_options: launched.append(port),
    )

    def serve(
        _hosts: tuple[str, ...],
        *,
        on_bound: Callable[[int], None],
        on_ready: Callable[[int], None],
        **_options: object,
    ) -> HostServed:
        on_bound(8139)
        assert launched == []
        if becomes_ready:
            on_ready(8139)
        return HostServed(report=None, restart=None)

    monkeypatch.setattr(serve_host, "run_server_on_hosts", serve)

    code = cli_entrypoint.main(
        [
            "--instance",
            str(tmp_path / "instance"),
            "start",
            "--host-launch",
            "initial",
        ]
    )

    assert code == 0
    assert launched == ([8139] if becomes_ready else [])
