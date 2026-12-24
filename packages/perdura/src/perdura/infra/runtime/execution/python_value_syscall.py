"""Normalize sandbox syscall arguments before syscall request persistence."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.execution.syscall import SandboxSyscallRequest


class SandboxSyscallArgumentNormalizer(Protocol):
    async def normalize(
        self,
        request: SandboxSyscallRequest,
        *,
        admit: bool,
    ) -> SandboxSyscallRequest: ...


class IdentitySandboxSyscallArgumentNormalizer:
    """Explicit normalizer for runtimes that expose no Python-value operations."""

    async def normalize(
        self,
        request: SandboxSyscallRequest,
        *,
        admit: bool,
    ) -> SandboxSyscallRequest:
        del admit
        return request


__all__ = [
    "IdentitySandboxSyscallArgumentNormalizer",
    "SandboxSyscallArgumentNormalizer",
]
