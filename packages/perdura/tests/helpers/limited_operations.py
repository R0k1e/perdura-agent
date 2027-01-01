"""Give operations of a real Host the class of a wait with a number.

The product gives that class to waits that their own provider ends. A test of
what a limit does needs one on a call it can hold.
"""

from collections.abc import Collection
from dataclasses import replace

import pytest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.ownership import PluginContributionOwner
from perdura.kernel.vfs.dispatcher import VFSDispatcher


def limit_operations(monkeypatch: pytest.MonkeyPatch, names: Collection[str]) -> None:
    """End each call of these operations at the five second class."""

    original = VFSDispatcher.register_kernel_ops

    def limited(
        self: VFSDispatcher,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        original(
            self,
            tuple(
                replace(operation, ceiling=SyscallCeiling.SETTLE)
                if operation.name in names
                else operation
                for operation in ops
            ),
            owner=owner,
        )

    monkeypatch.setattr(VFSDispatcher, "register_kernel_ops", limited)


__all__ = ["limit_operations"]
