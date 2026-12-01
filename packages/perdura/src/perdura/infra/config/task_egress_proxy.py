"""Resolve the immutable Host-side route for Task external egress."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from perdura.abi.execution.network import (
    TaskEgressProxySetting,
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.process_environment import HostExecutionSnapshot

_STANDARD_PROXY_GROUPS: tuple[tuple[str, ...], ...] = (
    ("HTTPS_PROXY", "https_proxy"),
    ("HTTP_PROXY", "http_proxy"),
    ("ALL_PROXY", "all_proxy"),
)
_SCUTIL_PROXY = ("/usr/sbin/scutil", "--proxy")
_MACOS_SYSTEM_SOURCE = "macos_system"


@dataclass(frozen=True)
class TaskEgressProxyResolution:
    """One startup-frozen route and the redacted source that selected it."""

    proxy: TaskEgressUpstreamProxy | None
    source: str

    @property
    def diagnostic_endpoint(self) -> str | None:
        """Return only the validated host and port for startup diagnostics."""

        if self.proxy is None:
            return None
        return self.proxy.diagnostic_endpoint


def _environment_candidates(
    environment: Mapping[str, str],
) -> tuple[tuple[str, TaskEgressUpstreamProxy], ...]:
    candidates: list[tuple[str, TaskEgressUpstreamProxy]] = []
    for group in _STANDARD_PROXY_GROUPS:
        for name in group:
            value = environment.get(name, "").strip()
            if not value:
                continue
            if "://" not in value:
                value = f"http://{value}"
            try:
                proxy = TaskEgressUpstreamProxy(endpoint=value)
            except ValueError:
                raise ValueError(
                    "task_egress_proxy: invalid standard proxy environment "
                    f"variable {name}; expected an http://, socks5:// or "
                    "socks5h:// host:port endpoint"
                ) from None
            candidates.append((name, proxy))
    return tuple(candidates)


def _no_proxy_entries(environment: Mapping[str, str]) -> tuple[str, ...]:
    for name in ("NO_PROXY", "no_proxy"):
        value = environment.get(name, "").strip()
        if value:
            return tuple(item.strip() for item in value.split(",") if item.strip())
    return ()


def parse_scutil_proxy(text: str) -> TaskEgressUpstreamProxy | None:
    """Read an unauthenticated HTTP/HTTPS proxy from ``scutil --proxy`` output."""

    values: dict[str, str] = {}
    for line in text.splitlines():
        if " : " not in line:
            continue
        key, _, raw = line.partition(" : ")
        values[key.strip()] = raw.strip()
    for enable_key, host_key, port_key in (
        ("HTTPSEnable", "HTTPSProxy", "HTTPSPort"),
        ("HTTPEnable", "HTTPProxy", "HTTPPort"),
    ):
        if values.get(enable_key) != "1":
            continue
        host = values.get(host_key, "").strip()
        port = values.get(port_key, "").strip()
        if not host or not port:
            continue
        try:
            return TaskEgressUpstreamProxy(endpoint=f"http://{host}:{port}")
        except ValueError:
            return None
    return None


def macos_system_http_proxy() -> TaskEgressUpstreamProxy | None:
    """The macOS System Settings HTTP/HTTPS proxy, or none."""

    if sys.platform != "darwin":
        return None
    try:
        completed = subprocess.run(
            _SCUTIL_PROXY,
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return parse_scutil_proxy(completed.stdout)


def resolve_task_egress_proxy(
    setting: TaskEgressProxySetting,
    host_environment: HostExecutionSnapshot,
    *,
    system_http_proxy: Callable[[], TaskEgressUpstreamProxy | None] | None = None,
) -> TaskEgressProxyResolution:
    """Resolve one Task egress route from static input and startup evidence.

    The caller supplies the immutable startup snapshot deliberately: this
    function never reads live ``os.environ`` and therefore cannot change route
    selection after composition has begun. When ``auto`` finds no standard
    proxy variable, it may read the OS HTTP/HTTPS proxy through
    ``system_http_proxy`` (macOS ``scutil --proxy`` by default).
    """

    environment = host_environment.mapping()
    no_proxy = _no_proxy_entries(environment)
    fixed = setting.fixed_proxy()
    if fixed is not None:
        return TaskEgressProxyResolution(
            proxy=fixed.model_copy(update={"no_proxy": no_proxy}),
            source="configuration",
        )
    if setting.is_direct:
        return TaskEgressProxyResolution(proxy=None, source="direct")

    candidates = _environment_candidates(environment)
    if candidates:
        name, proxy = candidates[0]
        return TaskEgressProxyResolution(
            proxy=proxy.model_copy(update={"no_proxy": no_proxy}), source=name
        )

    lookup = (
        system_http_proxy if system_http_proxy is not None else macos_system_http_proxy
    )
    system = lookup()
    if system is not None:
        return TaskEgressProxyResolution(
            proxy=system.model_copy(update={"no_proxy": no_proxy}),
            source=_MACOS_SYSTEM_SOURCE,
        )
    return TaskEgressProxyResolution(proxy=None, source="none")


__all__ = [
    "TaskEgressProxyResolution",
    "macos_system_http_proxy",
    "parse_scutil_proxy",
    "resolve_task_egress_proxy",
]
