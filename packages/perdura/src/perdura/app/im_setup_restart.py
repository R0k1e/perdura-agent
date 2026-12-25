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
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.plugin.gateway import IMSetupSessionState, IMSetupSessionStatus
from perdura.abi.plugin.gateway_setup_state import im_setup_state_output
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.app.syscall_reconciliation import (
    SyscallReconciliationEvidence,
    SyscallReconciliationEvidenceKind,
)
from perdura.kernel.plugin_configuration import validate_plugin_config_payload
from perdura.primitive.identities import ContextId, PluginName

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
class _SetupSession:
    session_id: str
    platform: str
    name: str


def _code_setup_session(operation: OperationRecord) -> _SetupSession | None:
    """The setup session a lost call of code belongs to, if it is a setup's."""

    if operation.run_id is not None or not isinstance(
        operation.origin, CodeRunOperationOrigin
    ):
        return None
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    if str(operation.request.name) == "im.setup.lifecycle":
        fields = arguments if arguments.get("kind") == "im_setup_lifecycle" else None
    elif str(operation.request.name) in _SETUP_ROUNDS:
        identity = arguments.get("identity")
        fields = (
            identity
            if isinstance(identity, dict)
            and identity.get("kind") == HandleIdentityKind.IM_SETUP.value
            else None
        )
    else:
        return None
    if fields is None:
        return None
    session_id, platform, name = (
        fields.get("session_id"),
        fields.get("platform"),
        fields.get("name"),
    )
    if not (
        isinstance(session_id, str)
        and isinstance(platform, str)
        and isinstance(name, str)
    ):
        return None
    return _SetupSession(session_id=session_id, platform=platform, name=name)


def is_code_setup_call(operation: OperationRecord) -> bool:
    """Whether a call belongs to a setup code started, which a Host stop leaves open."""

    return _code_setup_session(operation) is not None


async def lost_setup_evidence(
    context_id: ContextId,
    operation: OperationRecord,
    *,
    account_exists: SetupAccountExists,
) -> SyscallReconciliationEvidence | None:
    """How one lost setup call ends, or None when it is not a setup's call."""

    session = _code_setup_session(operation)
    if session is None:
        return None
    if await account_exists(context_id, session.platform, session.name):
        value = (
            {}
            if str(operation.request.name) == "im.setup.lifecycle"
            else im_setup_state_output(
                IMSetupSessionStatus(
                    session_id=session.session_id,
                    platform=session.platform,
                    name=session.name,
                    state=IMSetupSessionState.COMPLETED,
                )
            )
        )
        return SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.PROVEN_SUCCESS,
            result=SyscallResult(value=value),
        )
    return SyscallReconciliationEvidence(
        kind=SyscallReconciliationEvidenceKind.PROVEN_FAILURE,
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
    "is_code_setup_call",
    "lost_setup_evidence",
]
