"""Whether an account may be written by the setup session that asks for it.

A setup goes on after the call that began it returned. Its Operation names the
session, the account and the Plugin package it was admitted for, and only that
account may be written in its name.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.plugin_commands import ConfigureContextPlugin
from perdura.kernel.context.rows import OPERATION, ContextTransaction
from perdura.primitive.identities import OperationId
from pydantic import JsonValue, ValidationError

_SETUP = SyscallName("im.setup.lifecycle")
_BEGIN = SyscallName("im.setup.begin")
_REFRESH = SyscallName("im.setup.refresh")


def require_admitted_setup(
    tx: ContextTransaction, data: ConfigureContextPlugin, setup_id: OperationId
) -> None:
    """Refuse an account that this open setup session was not admitted for."""

    setup = tx.get(OPERATION, str(setup_id))
    if setup is None:
        raise ContextCommandRefused(
            "IM profile write requires its exact executing setup lifecycle"
        )
    admitted = setup.request.arguments
    if not isinstance(admitted, dict):
        raise ContextCommandRefused("IM setup lifecycle arguments are not an object")
    if (
        setup.context_id != data.context_id
        or not isinstance(setup.origin, CodeRunOperationOrigin)
        or setup.phase is not OperationPhase.EXECUTING
        or setup.request.name != _SETUP
        or admitted.get("kind") != "im_setup_lifecycle"
        or admitted.get("session_id") != data.lifecycle_session_id
    ):
        raise ContextCommandRefused(
            "IM profile write requires its exact executing setup lifecycle"
        )
    source_id = admitted.get("source_operation_id")
    source = tx.get(OPERATION, source_id) if isinstance(source_id, str) else None
    if (
        source is None
        or source.context_id != data.context_id
        or source.origin != setup.origin
        or source.request.name not in {_BEGIN, _REFRESH}
        or source.outcome not in {None, OperationOutcome.SUCCEEDED}
    ):
        raise ContextCommandRefused(
            "IM profile write does not match its admitted setup operation"
        )
    asked = source.request.arguments
    if not isinstance(asked, dict):
        raise ContextCommandRefused("IM setup source arguments are not an object")
    begins = source.request.name == _BEGIN
    tool = source.request.tool_name or ""
    if (
        tool != (setup.request.tool_name or "")
        or not tool.startswith("comms.")
        or not tool.endswith(".setup.begin" if begins else ".setup.refresh")
        or (begins and asked.get("scope") != "context")
        or (not begins and asked.get("session_id") != data.lifecycle_session_id)
    ):
        raise ContextCommandRefused(
            "IM profile write is outside its original native Context setup Tool"
        )
    account = admitted.get("name")
    if not isinstance(account, str) or not account.strip():
        raise ContextCommandRefused("IM setup lifecycle has no exact profile identity")
    if begins and (asked.get("name") or "main") != account:
        raise ContextCommandRefused(
            "IM setup profile does not match its admitted begin operation"
        )
    _require_account(data, account)
    _require_package(data, admitted.get("provider_binding"))
    # It goes on while its Context is open, also after the code ended.
    require_live_call(
        tx,
        setup,
        goal_epoch=tx.context.permission_goal_epoch,
        require_interactive=False,
    )


def _require_account(data: ConfigureContextPlugin, account: str) -> None:
    try:
        written = IMPluginConfig.model_validate(data.configuration.config.values)
    except ValidationError as error:
        raise ContextCommandRefused(
            "IM profile write does not contain a valid profile configuration"
        ) from error
    if sum(profile.name == account for profile in written.profiles) != 1:
        raise ContextCommandRefused(
            "IM profile write does not match its admitted profile identity"
        )


def _require_package(data: ConfigureContextPlugin, package: JsonValue) -> None:
    if not isinstance(package, dict):
        raise ContextCommandRefused("IM setup lifecycle has no provider binding")
    if package.get("name") != str(data.configuration.name) or package.get(
        "content_digest"
    ) != str(data.configuration.config.content_digest):
        raise ContextCommandRefused(
            "IM profile write does not match its admitted provider binding"
        )


__all__ = ["require_admitted_setup"]
