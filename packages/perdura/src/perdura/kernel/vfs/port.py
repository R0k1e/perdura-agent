"""Kernel VFS dispatcher Protocol."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.handle_work import EffectEntry
from perdura.abi.execution.syscall import SyscallRequest, SyscallResult
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.ownership import PluginContributionOwner


class IVFSDispatcher(Protocol):
    async def dispatch(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        entry: EffectEntry | None = None,
    ) -> SyscallResult: ...

    def register_kernel_op(
        self,
        registration: KernelOperationRegistration,
        *,
        owner: PluginContributionOwner,
    ) -> None: ...

    def register_kernel_ops(
        self,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None: ...

    def unregister_kernel_ops(
        self,
        resource_types: tuple[str, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None: ...

    def has_provider(
        self,
        resource_type: str,
        *,
        owner: PluginContributionOwner,
    ) -> bool: ...


__all__ = ["IVFSDispatcher"]
