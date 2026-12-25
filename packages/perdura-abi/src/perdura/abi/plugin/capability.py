"""Canonical execution authority and plugin capability contracts."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.execution.syscall import SyscallError
from perdura.abi.plugin.permission import PermissionRequest
from pydantic import TypeAdapter


class AccessScope(StrEnum):
    FILE = "FILE"
    PROCESS = "PROCESS"


REQUESTABLE_PERMISSIONS_KEY = "requestable_permissions"

_PERMISSION_REQUEST_LIST = TypeAdapter(tuple[PermissionRequest, ...])


def published_requestable_permissions(
    *,
    error: SyscallError | None,
) -> tuple[PermissionRequest, ...]:
    """Read what one settled operation record published as requestable."""

    if error is None or not isinstance(error.details, dict):
        return ()
    published = error.details.get(REQUESTABLE_PERMISSIONS_KEY)
    if not isinstance(published, list) or not published:
        return ()
    return _PERMISSION_REQUEST_LIST.validate_python(published)


REQUESTABLE_ALTERNATIVES_KEY = "requestable_alternatives"


def published_requestable_alternatives(
    *,
    error: SyscallError | None,
) -> tuple[PermissionRequest, ...]:
    """Read the permissions one refusal offers as alternatives, one to be asked."""

    if error is None or not isinstance(error.details, dict):
        return ()
    published = error.details.get(REQUESTABLE_ALTERNATIVES_KEY)
    if not isinstance(published, list) or not published:
        return ()
    return _PERMISSION_REQUEST_LIST.validate_python(published)


__all__ = [
    "REQUESTABLE_ALTERNATIVES_KEY",
    "REQUESTABLE_PERMISSIONS_KEY",
    "AccessScope",
    "published_requestable_alternatives",
    "published_requestable_permissions",
]
