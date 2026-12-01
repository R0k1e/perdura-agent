"""The built-in default this host contributes: its timezone.

Read once, at the composition root that builds the initial instance settings.
Discovery is I/O and stays out of the models: a Pydantic default that read the
environment would make every construction of that model a syscall, and would
give the same field two answers depending on where it was constructed.

It never raises: a host that declares no zone is a host running in UTC, an
answer the settings document reports as a built-in default like any other.
The host contributes no Agent language. That language is the person's, set by
a scope or left unset, never the machine's: a Host runs in English or the C
locale whatever language the person writes.
"""

from __future__ import annotations

from loguru import logger
from perdura.abi.temporal import resolve_timezone
from perdura.kernel.instance.settings_models import HostEnvironmentDefaults
from tzlocal import get_localzone_name

_FALLBACK_TIMEZONE_NAME = "UTC"


def timezone_name_from_host(declared_zone_name: str | None) -> str:
    """The IANA zone to run in, given what the host declared.

    A zone this build has no data for is treated the same as no zone at all:
    the instance runs in UTC and says so, rather than failing to start over a
    field the operator can set explicitly.
    """
    if declared_zone_name is None:
        return _FALLBACK_TIMEZONE_NAME
    normalized = declared_zone_name.strip()
    if not normalized:
        return _FALLBACK_TIMEZONE_NAME
    try:
        resolve_timezone(normalized)
    except ValueError:
        logger.warning(
            "host_environment_defaults.timezone_name_from_host: host declares an "
            "unresolvable timezone; declared={declared!r} falling_back_to={fallback!r}",
            declared=normalized,
            fallback=_FALLBACK_TIMEZONE_NAME,
        )
        return _FALLBACK_TIMEZONE_NAME
    return normalized


def host_timezone_name() -> str:
    """This host's IANA timezone, or UTC when it does not resolve to one."""
    try:
        declared = get_localzone_name()
    # Deliberately wide: tzlocal reads /etc/localtime, the TZ variable, or the
    # Windows registry depending on platform, and raises whatever those layers
    # raise. This runs on the startup path, where no way of failing to read the
    # host's clock settings is a reason not to start.
    except Exception:
        logger.warning(
            "host_environment_defaults.host_timezone_name: the host timezone "
            "could not be read; falling_back_to={fallback!r}",
            fallback=_FALLBACK_TIMEZONE_NAME,
        )
        return _FALLBACK_TIMEZONE_NAME
    return timezone_name_from_host(declared)


def discover_host_environment_defaults() -> HostEnvironmentDefaults:
    """Read the host-owned default, once, for the composition root."""
    return HostEnvironmentDefaults(timezone_name=host_timezone_name())


__all__ = [
    "discover_host_environment_defaults",
    "host_timezone_name",
    "timezone_name_from_host",
]
