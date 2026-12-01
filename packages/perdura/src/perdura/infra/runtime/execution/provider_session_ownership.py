"""Resolve provider proofs from the Run's actual contribution-owner chain."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.infra.runtime.execution.provider_owned_tool_effects import (
    proof_owner_operation,
    provider_syscall_matches,
)
from perdura.kernel.execution.handle_authorities import (
    HeldObjectAuthority,
    ResourceAuthorityIndex,
)
from perdura.primitive.identities import ContextId, RunId


@runtime_checkable
class ExecutionRegistrarIndex(Protocol):
    def resolve_runtime_execution_registrar(
        self,
        operation_name: str,
        *,
        chain: ContributionOwnerChain,
    ) -> PluginKernelOpRegistrar | None: ...

    def resolve_runtime_held_object_authority(
        self,
        handle_type: str,
        *,
        chain: ContributionOwnerChain,
    ) -> HeldObjectAuthority | None: ...


@runtime_checkable
class ShellSessionProof(Protocol):
    def shell_session_is_owned(
        self,
        *,
        session_id: str,
        context_id: str,
        run_id: str,
    ) -> bool: ...


@runtime_checkable
class McpSessionProof(Protocol):
    def mcp_session_is_owned(
        self,
        *,
        session_id: str,
        server_name: str | None,
        context_id: str,
        run_id: str,
    ) -> bool: ...


@runtime_checkable
class ProviderEffectAuthority(Protocol):
    async def require_owned_tool_effect_authority(
        self, arguments: JsonObject, *, syscall_name: str, ctx: StepKernelCtx
    ) -> bool: ...


@dataclass(frozen=True)
class RuntimeProviderSessionOwnership:
    index: ResourceAuthorityIndex
    chain: ContributionOwnerChain

    def _runtime_index(self) -> ExecutionRegistrarIndex:
        if not isinstance(self.index, ExecutionRegistrarIndex):
            raise TypeError(
                "Provider ownership requires the runtime's actual registrar index"
            )
        return self.index

    def _registrar(self, operation_name: str) -> PluginKernelOpRegistrar | None:
        return self._runtime_index().resolve_runtime_execution_registrar(
            operation_name, chain=self.chain
        )

    def shell_session_is_owned(
        self,
        *,
        session_id: str,
        context_id: ContextId,
        run_id: RunId,
    ) -> bool:
        driver = self._runtime_index().resolve_runtime_held_object_authority(
            "ShellSessionHandle", chain=self.chain
        )
        return isinstance(driver, ShellSessionProof) and driver.shell_session_is_owned(
            session_id=session_id,
            context_id=context_id,
            run_id=run_id,
        )

    def mcp_session_is_owned(
        self,
        *,
        session_id: str,
        server_name: str | None,
        context_id: ContextId,
        run_id: RunId,
    ) -> bool:
        driver = self._runtime_index().resolve_runtime_held_object_authority(
            "MCPHandle", chain=self.chain
        )
        return isinstance(driver, McpSessionProof) and driver.mcp_session_is_owned(
            session_id=session_id,
            server_name=server_name,
            context_id=context_id,
            run_id=run_id,
        )

    async def provider_effect_is_owned(
        self,
        identity: str,
        arguments: JsonObject,
        *,
        syscall_name: str,
        ctx: StepKernelCtx,
    ) -> bool:
        if not provider_syscall_matches(identity, syscall_name):
            return False
        provider = self._registrar(proof_owner_operation(identity, syscall_name))
        if not isinstance(provider, ProviderEffectAuthority):
            return False
        return await provider.require_owned_tool_effect_authority(
            arguments, syscall_name=syscall_name, ctx=ctx
        )
