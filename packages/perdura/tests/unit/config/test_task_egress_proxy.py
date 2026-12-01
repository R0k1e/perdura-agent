"""The Task egress proxy setting resolves one immutable Host-side route."""

from __future__ import annotations

import pytest
from perdura.abi.execution.network import (
    TaskEgressProxySetting,
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.process_environment import capture_host_execution_snapshot
from perdura.infra.config.task_egress_proxy import (
    parse_scutil_proxy,
    resolve_task_egress_proxy,
)
from perdura.kernel.config import SecurityConfig
from pydantic import ValidationError


def _snapshot(**values: str):
    return capture_host_execution_snapshot(values)


@pytest.mark.parametrize(
    ("setting", "root"),
    [
        ("auto", "auto"),
        (" direct ", "direct"),
        (" http://proxy.example.test:3128/ ", "http://proxy.example.test:3128"),
    ],
)
def test_task_egress_proxy_setting_accepts_auto_direct_or_fixed_endpoint(
    setting: str,
    root: str,
) -> None:
    assert TaskEgressProxySetting(setting).root == root


@pytest.mark.parametrize(
    "setting",
    [
        "https://proxy.example.test:3128",
        "socks4://proxy.example.test:1080",
        "http://proxy.example.test",
        "http://proxy.example.test:0",
        "http://proxy.example.test:65536",
        "http://:password@proxy.example.test:3128",  # pragma: allowlist secret
        "http://proxy.example.test:3128/path",
        "http://proxy.example.test:3128?pac=1",
        "http://proxy.example.test:3128#fragment",
        "unknown-mode",
    ],
)
def test_task_egress_proxy_setting_rejects_unsupported_values(setting: str) -> None:
    with pytest.raises(ValidationError):
        TaskEgressProxySetting(setting)


def test_security_config_defaults_to_auto() -> None:
    config = SecurityConfig()

    assert config.task_egress_proxy.root == "auto"


def test_security_config_accepts_the_scalar_fixed_endpoint() -> None:
    config = SecurityConfig(task_egress_proxy=" http://proxy.example.test:3128/ ")

    assert config.task_egress_proxy.root == "http://proxy.example.test:3128"


def test_explicit_fixed_endpoint_wins_over_startup_environment() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("http://configured.example.test:3128"),
        _snapshot(HTTPS_PROXY="http://environment.example.test:8080"),
    )

    assert resolution.source == "configuration"
    assert resolution.proxy is not None
    assert resolution.proxy.endpoint == "http://configured.example.test:3128"


def test_direct_wins_over_startup_environment() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("direct"),
        _snapshot(HTTPS_PROXY="http://environment.example.test:8080"),
    )

    assert resolution.source == "direct"
    assert resolution.proxy is None


def test_auto_uses_standard_proxy_precedence() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(
            ALL_PROXY="http://proxy.example.test:3128",
            HTTP_PROXY="http://proxy.example.test:3128",
            HTTPS_PROXY="http://proxy.example.test:3128",
        ),
    )

    assert resolution.source == "HTTPS_PROXY"
    assert resolution.proxy is not None
    assert resolution.proxy.endpoint == "http://proxy.example.test:3128"


def test_auto_collapses_equal_case_variants() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(
            HTTP_PROXY="http://proxy.example.test:3128/",
            http_proxy="http://proxy.example.test:3128",
        ),
    )

    assert resolution.source == "HTTP_PROXY"
    assert resolution.proxy is not None
    assert resolution.proxy.endpoint == "http://proxy.example.test:3128"


def test_auto_prefers_https_proxy_over_a_different_all_proxy() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(
            HTTP_PROXY="http://http.example.test:1",
            HTTPS_PROXY="http://https.example.test:2",
            ALL_PROXY="socks5://all.example.test:3",
        ),
    )

    assert resolution.source == "HTTPS_PROXY"
    assert resolution.proxy is not None
    assert resolution.proxy.host == "https.example.test"


@pytest.mark.parametrize(
    ("value", "scheme"),
    [
        ("socks5://127.0.0.1:7890", "socks5"),
        ("socks5h://127.0.0.1:7890", "socks5h"),
        ("127.0.0.1:7890", "http"),
    ],
)
def test_a_socks_or_bare_all_proxy_is_used_rather_than_stopping_startup(
    value: str, scheme: str
) -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"), _snapshot(ALL_PROXY=value)
    )

    assert resolution.source == "ALL_PROXY"
    assert resolution.proxy is not None
    assert resolution.proxy.scheme == scheme
    assert resolution.proxy.port == 7890


def test_auto_carries_no_proxy_entries_and_hides_credentials_from_diagnostics() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(
            HTTPS_PROXY="socks5h://agent:secret@127.0.0.1:7890",  # pragma: allowlist secret
            NO_PROXY="localhost, .internal.test",
        ),
    )

    assert resolution.proxy is not None
    assert resolution.proxy.bypasses("db.internal.test")
    assert not resolution.proxy.bypasses("example.com")
    assert resolution.proxy.username == "agent"
    assert resolution.diagnostic_endpoint == "socks5h://127.0.0.1:7890"
    assert "secret" not in repr(resolution)


def test_auto_without_environment_preserves_direct_route() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(),
        system_http_proxy=lambda: None,
    )

    assert resolution.source == "none"
    assert resolution.proxy is None


def test_parse_scutil_proxy_prefers_https() -> None:
    proxy = parse_scutil_proxy(
        """
<dictionary> {
  HTTPEnable : 1
  HTTPPort : 8080
  HTTPProxy : 10.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 7890
  HTTPSProxy : 127.0.0.1
}
"""
    )

    assert proxy is not None
    assert proxy.endpoint == "http://127.0.0.1:7890"


def test_auto_reads_the_os_http_proxy_when_environment_is_empty() -> None:
    system = TaskEgressUpstreamProxy(endpoint="http://127.0.0.1:7890")
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(),
        system_http_proxy=lambda: system,
    )

    assert resolution.source == "macos_system"
    assert resolution.proxy == system


def test_auto_environment_wins_over_the_os_http_proxy() -> None:
    resolution = resolve_task_egress_proxy(
        TaskEgressProxySetting("auto"),
        _snapshot(HTTPS_PROXY="http://env.example.test:3128"),
        system_http_proxy=lambda: TaskEgressUpstreamProxy(
            endpoint="http://127.0.0.1:7890"
        ),
    )

    assert resolution.source == "HTTPS_PROXY"
    assert resolution.proxy is not None
    assert resolution.proxy.endpoint == "http://env.example.test:3128"


def test_auto_uses_the_frozen_snapshot_not_live_environment() -> None:
    snapshot = _snapshot(HTTPS_PROXY="http://initial.example.test:3128")
    # The resolver receives only the snapshot; a later process environment
    # change cannot affect the route selected for this Host lifetime.
    resolution = resolve_task_egress_proxy(TaskEgressProxySetting("auto"), snapshot)

    assert resolution.proxy is not None
    assert resolution.proxy.endpoint == "http://initial.example.test:3128"
