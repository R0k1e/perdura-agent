"""Pre-effect proofs against provider-held sessions and canonical Operations."""

from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.im_operation import IMOperation
from perdura.primitive.identities import ContextId, RunId


class ProviderSessionOwnership(Protocol):
    async def provider_effect_is_owned(
        self,
        identity: str,
        arguments: JsonObject,
        *,
        syscall_name: str,
        ctx: StepKernelCtx,
    ) -> bool: ...

    def shell_session_is_owned(
        self, *, session_id: str, context_id: ContextId, run_id: RunId
    ) -> bool: ...

    def mcp_session_is_owned(
        self,
        *,
        session_id: str,
        server_name: str | None,
        context_id: ContextId,
        run_id: RunId,
    ) -> bool: ...


_PROVIDER_SYSCALLS = {
    "shell.invocation.get": frozenset({"operation.result.read"}),
    "shell.invocation.observe": frozenset({"shell.invocation_observe"}),
    "shell.invocation.history": frozenset({"shell.invocation_history"}),
    "shell.invocation.cancel": frozenset({"shell.invocation_cancel"}),
    "mcp.call.get": frozenset({"operation.result.read"}),
    "package.get": frozenset({"operation.result.read"}),
    "comms.email.connect.get": frozenset({"operation.result.read"}),
    "comms.email.connect.cancel": frozenset({"email.connect_cancel"}),
    "shell.session.close": frozenset({"shell.close"}),
    "shell.session.history": frozenset({"shell.session_history"}),
    "mcp.list": frozenset({"mcp.list", "mcp.list_configured"}),
    "mcp.close": frozenset({"mcp.close"}),
    "packages.list": frozenset({"runtime.package.list.start"}),
    "comms.list_configured": frozenset({"im.list_configured"}),
    "comms.profile.sessions": frozenset({"im.list_sessions"}),
    "comms.email.list": frozenset({"email.list_messages"}),
    "comms.email.list_folders": frozenset({"email.list_folders"}),
    "comms.email.message.get": frozenset({"email.get_message"}),
    "comms.email.disconnect": frozenset({"email.disconnect"}),
    "comms.profile.activate_for_context": frozenset(
        {IMOperation.ACTIVATE_FOR_CONTEXT.value}
    ),
    "comms.session.attach": frozenset({ChannelOperation.ATTACH_IM_SESSION.value}),
    "comms.session.send": frozenset({ChannelOperation.SEND.value}),
    "mcp.connect": frozenset({"mcp.connect"}),
    "mcp.call": frozenset({"mcp.list", "mcp.call"}),
}
# The provider whose state proves an identity, where it is not the one that
# registers the syscall: an IM session's Channel calls are proven by its setup.
_PROOF_OWNERS = {
    "comms.session.attach": IMOperation.ACTIVATE_FOR_CONTEXT.value,
    "comms.session.send": IMOperation.ACTIVATE_FOR_CONTEXT.value,
}


def provider_syscall_matches(identity: str, syscall_name: str) -> bool:
    return syscall_name in _PROVIDER_SYSCALLS.get(identity, frozenset())


def proof_owner_operation(identity: str, syscall_name: str) -> str:
    """The registered operation whose provider proves one identity's ownership."""

    return _PROOF_OWNERS.get(identity, syscall_name)
