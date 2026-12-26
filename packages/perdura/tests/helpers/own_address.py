"""An address of this machine that is not its loopback."""

from __future__ import annotations

import ipaddress
import socket

import psutil


def own_address() -> str:
    """The first address of a running interface that another machine could use.

    A Task's own network environment has a loopback of its own, so an origin the
    Task has to leave it for listens here. Read from the interfaces: asking the
    route to an outside address would be an attempt to go outside.
    """

    running = psutil.net_if_stats()
    for interface, addresses in psutil.net_if_addrs().items():
        if not running[interface].isup:
            continue
        for stated in addresses:
            if stated.family is not socket.AF_INET:
                continue
            address = ipaddress.ip_address(stated.address)
            if not address.is_loopback and not address.is_link_local:
                return stated.address
    raise RuntimeError("This machine has no running interface beside its loopback")


__all__ = ["own_address"]
