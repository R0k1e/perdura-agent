"""Provider proofs resolve the installed registrar on the admitted owner chain."""

from pathlib import Path

from helpers.plugin_runtime_context import bare_runtime_context
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    PluginKernelOpRegistrar,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import OwnerScopeKind, contribution_owner_chain
from perdura.app.plugin_host.deferred_bindings import DeferredRegistrar, DeferredRuntime
from perdura.infra.runtime.execution.provider_session_ownership import (
    RuntimeProviderSessionOwnership,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
)


def _deferred(
    provider: PluginKernelOpRegistrar,
    *,
    calls: list[str],
    owner: str,
    held_handle_types: frozenset[str] = frozenset(),
) -> DeferredRegistrar:
    reference = PluginCallableReference(module="runtime", attribute="build")

    def factory(context: object) -> PluginKernelOpRegistrar:
        calls.append(owner)
        return provider

    modules = PluginModulePackage(
        name=PluginName(owner),
        content_digest=PluginContentDigest("a" * 64),
        root=Path("."),
    )
    return DeferredRegistrar(
        kernel_registrar_document(
            reference, provider.ops(), held_handle_types=held_handle_types
        ),
        DeferredRuntime(
            modules,
            reference,
            bare_runtime_context(modules),
            PluginKernelOpRegistrar,
            lambda package, reference: factory,
        ),
    )


def test_deferred_session_proof_reads_only_the_acquired_provider() -> None:
    class Provider:
        held_handle_types = frozenset({"MCPHandle"})

        def ops(self) -> tuple[KernelOperationRegistration, ...]:
            async def connect() -> object:
                return None

            return (
                KernelOperationRegistration(
                    name="mcp.connect",
                    provider=connect,
                    ceiling=SyscallCeiling.INLINE,
                ),
            )

        async def shutdown(self) -> None:
            return None

        def holds(self, identity: object, *, context_id: ContextId) -> bool:
            return False

        def recorded_end(self, identity: object, *, context_id: ContextId) -> None:
            return None

        def mcp_session_is_owned(
            self,
            *,
            session_id: str,
            server_name: str | None,
            context_id: str,
        ) -> bool:
            return (session_id, server_name, context_id) == (
                "held",
                "server",
                "context",
            )

    calls: list[str] = []
    provider = Provider()
    deferred = _deferred(
        provider, calls=calls, owner="mcp", held_handle_types=provider.held_handle_types
    )
    registry = RuntimeDriverRegistry(None, browser_driver=None)
    registry.install_execution_registrar(
        deferred, owner="mcp", scope=(OwnerScopeKind.CONTEXT, "context")
    )
    chain = contribution_owner_chain(context_lineage=(ContextId("context"),))
    proof = RuntimeProviderSessionOwnership(index=registry, chain=chain)
    assert registry.resolve_held_object_authority("MCPHandle", chain=chain) is deferred
    assert (
        proof.mcp_session_is_owned(
            session_id="held",
            server_name="server",
            context_id=ContextId("context"),
        )
        is False
    )
    assert calls == []
    assert (
        registry.resolve_runtime_execution_registrar("mcp.connect", chain=chain)
        is provider
    )
    assert (
        proof.mcp_session_is_owned(
            session_id="held",
            server_name="server",
            context_id=ContextId("context"),
        )
        is True
    )
    assert (
        proof.mcp_session_is_owned(
            session_id="unknown",
            server_name="server",
            context_id=ContextId("context"),
        )
        is False
    )
    assert (
        proof.mcp_session_is_owned(
            session_id="held",
            server_name="server",
            context_id=ContextId("foreign"),
        )
        is False
    )
    assert calls == ["mcp"]
