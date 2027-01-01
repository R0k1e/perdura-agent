"""How a restart ends an IM setup that code started and the Host lost.

The provider's sign-in lives in the Host that started it, so a restart ends
the wait. The setup still ends one of two ways: completed when the account it
was creating now exists, else with a cause that tells the person to set it up
again.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_owned_operations import im_setup_lifecycle_id
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.plugin.gateway import IMSetupSessionState, IMSetupSessionStatus
from perdura.abi.plugin.gateway_setup_state import im_setup_state_output
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.plugin_configuration import validate_plugin_config_payload
from perdura.kernel.syscall.commands import OperationEnd
from perdura.primitive.identities import ContextId, PluginName

_SESSION = "im.setup.lifecycle"
_SETUP_ROUNDS = frozenset(
    {
        IMOperation.SETUP_BEGIN.value,
        IMOperation.SETUP_REFRESH.value,
        IMOperation.SETUP_SETTLE.value,
    }
)
_HOST_RESTARTED = "The Host restarted while this setup waited; set it up again."

type SetupAccountExists = Callable[[ContextId, str, str], Awaitable[bool]]
"""Whether a Context's configuration now holds the named account of a platform."""


@dataclass(frozen=True)
class SetupSession:
    """The login one setup call waited for, and the account it is to make."""

    session_id: str
    platform: str
    name: str


def is_code_setup_call(operation: NativeOperationRecord) -> bool:
    """Whether a call belongs to a setup code started, which a Host stop leaves open."""

    name = str(operation.request.name)
    return (
        operation.run_id is None
        and isinstance(operation.origin, CodeRunOperationOrigin)
        and (name == _SESSION or (name in _SETUP_ROUNDS and operation.returned_handle))
    )


def lost_setup_session(
    rows: RowReader, operation: NativeOperationRecord
) -> SetupSession | None:
    """The session of a lost setup call. One that opened it names only its account."""

    if not is_code_setup_call(operation):
        return None
    opened = rows.get(OPERATION, str(im_setup_lifecycle_id(operation.operation_id)))
    arguments = (opened or operation).request.arguments
    if not isinstance(arguments, dict):
        return None
    session_id, platform, name = (
        arguments.get("session_id"),
        arguments.get("platform"),
        arguments.get("name"),
    )
    if not (
        isinstance(session_id, str)
        and isinstance(platform, str)
        and isinstance(name, str)
    ):
        return None
    return SetupSession(session_id=session_id, platform=platform, name=name)


async def lost_setup_end(
    operation: NativeOperationRecord,
    session: SetupSession,
    *,
    account_exists: SetupAccountExists,
) -> OperationEnd:
    """How one lost setup call ends."""

    if await account_exists(operation.context_id, session.platform, session.name):
        value = (
            {}
            if str(operation.request.name) == _SESSION
            else im_setup_state_output(
                IMSetupSessionStatus(
                    session_id=session.session_id,
                    platform=session.platform,
                    name=session.name,
                    state=IMSetupSessionState.COMPLETED,
                )
            )
        )
        return OperationEnd(
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value=value),
        )
    return OperationEnd(
        outcome=OperationOutcome.FAILED,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("im_setup_host_restarted"),
            developer=DeveloperDiagnostic(summary=_HOST_RESTARTED),
            agent_sentence=stated_text_sentence(
                None, _HOST_RESTARTED, FailureClause.DID_NOT_COMPLETE
            ),
            details={
                "session_id": session.session_id,
                "platform": session.platform,
                "name": session.name,
            },
        ),
    )


@dataclass(frozen=True)
class ConfiguredSetupAccounts:
    """Read whether an account is configured, as `comms.list_configured` sees it."""

    configurations: ContextRuntimeQueries

    async def __call__(self, context_id: ContextId, platform: str, name: str) -> bool:
        configuration = await self.configurations.prepared_resident(context_id)
        plugin = PluginName(platform)
        selected = next(
            (item for item in configuration.plugins if item.name == plugin), None
        )
        if selected is None or selected.binding is None:
            return False
        effective = effective_context_plugin_configuration(
            configuration,
            plugin,
            inheritance_units=self.configurations.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units(platform),
        )
        if effective.config is None:
            return False
        values = IMPluginConfig.model_validate(
            validate_plugin_config_payload(
                effective.config.values, plugin_name=platform, scope="context"
            )
        )
        return any(profile.name == name for profile in values.profiles)


__all__ = [
    "ConfiguredSetupAccounts",
    "SetupAccountExists",
    "SetupSession",
    "is_code_setup_call",
    "lost_setup_end",
    "lost_setup_session",
]
