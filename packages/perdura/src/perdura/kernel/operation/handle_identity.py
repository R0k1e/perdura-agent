"""The Handle one Operation was requested for."""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.tool.handle_ready import HandlePublicIdentity
from perdura.abi.tool.handle_status import HandleIdentityKind
from pydantic import TypeAdapter

_HANDLE_IDENTITY: TypeAdapter[HandlePublicIdentity] = TypeAdapter(HandlePublicIdentity)
_HANDLE_IDENTITY_KINDS = frozenset(kind.value for kind in HandleIdentityKind)


def handle_public_identity(operation: OperationRecord) -> HandlePublicIdentity | None:
    """Return the public Handle identity an operation was requested for, if any.

    A Syscall carries a Handle identity exactly when an owning Run submitted it
    through a Handle; every other Syscall carries plain tool arguments and has
    no owner parked on ``handle.ready``.
    """

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    identity = arguments.get("identity")
    if not isinstance(identity, dict):
        return None
    if identity.get("kind") not in _HANDLE_IDENTITY_KINDS:
        return None
    return _HANDLE_IDENTITY.validate_python(identity)


__all__ = ["handle_public_identity"]
