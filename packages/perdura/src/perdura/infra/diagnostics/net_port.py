"""Identify the operating-system owner of a local listening port.

Identification is best-effort and never decides availability: a caller may only
observe the sockets of processes it owns, so `None` means "no owner could be
identified" — a free port, or a port held by another user. Whether a port can be
used is answered by binding it.

Enumeration is deliberately per-process. The system-wide psutil call is
all-or-nothing: on macOS it walks every pid and lets a single denied one abort
the whole sweep, so an unprivileged caller identifies nothing at all — not even
its own listeners.
"""

from __future__ import annotations

import ipaddress

import psutil
from pydantic import BaseModel

_WILDCARD_HOSTS: frozenset[str] = frozenset(
    {str(ipaddress.IPv4Address(0)), str(ipaddress.IPv6Address(0)), ""}
)


class PortOccupant(BaseModel, frozen=True):
    pid: int
    command: str

    def describe(self) -> str:
        return f"pid={self.pid} command={self.command!r}"


def _command_for(process: psutil.Process) -> str:
    try:
        cmdline = process.cmdline()
    except psutil.Error:
        return "<command unavailable>"
    if not cmdline:
        return "<command unavailable>"
    return " ".join(cmdline)


def _host_matches(listen_ip: str, host: str) -> bool:
    if listen_ip == host:
        return True
    if listen_ip in _WILDCARD_HOSTS:
        return True
    return host in _WILDCARD_HOSTS


def port_owner(host: str, port: int) -> PortOccupant | None:
    for process in psutil.process_iter():
        try:
            connections = process.net_connections(kind="inet")
        except psutil.Error:
            # Owned by another user, or gone since the scan started; either way
            # it cannot be attributed, so keep looking at the rest.
            continue
        for connection in connections:
            if connection.status != psutil.CONN_LISTEN:
                continue
            local_address = connection.laddr
            if not local_address or local_address.port != port:
                continue
            if not _host_matches(local_address.ip, host):
                continue
            return PortOccupant(pid=process.pid, command=_command_for(process))
    return None


__all__ = ["PortOccupant", "port_owner"]
