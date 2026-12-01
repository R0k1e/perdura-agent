"""Narrow inference lookup boundary used by Agent and Plugin composition."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from perdura.abi.plugin.ownership import ContributionOwnerChain

if TYPE_CHECKING:
    from perdura.abi.plugin.provider import ILLMService


class LLMRegistryPort(Protocol):
    """Resolve one model's inference service for one owner scope chain.

    The chain is required because a Job or Task may bind a provider package the
    Instance also binds: which package answers a model id is a property of the
    scope the work belongs to, not of the model id alone.
    """

    def get(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> ILLMService: ...

    def invalidate(self) -> None: ...

    async def prepare(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> ILLMService: ...


__all__ = ["LLMRegistryPort"]
