from __future__ import annotations

import ipaddress
from enum import StrEnum

LOCALHOST_IPV4 = "127.0.0.1"
ALL_INTERFACES_IPV4 = str(ipaddress.IPv4Address(0))
TAILSCALE_FUNNEL_PORT = 8443


class BindAccessScope(StrEnum):
    LOCAL_ONLY = "local-only"
