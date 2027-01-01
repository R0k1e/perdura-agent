"""Narrow inference lookup boundary used by Agent and Plugin composition."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from perdura.abi.plugin.ownership import ContributionOwnerChain

if TYPE_CHECKING:
    from perdura.abi.execution.deadline import LocalDeadline
    from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
    from perdura.kernel.execution.provider_calls import ProviderCallLog
    from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
    from returns.result import Result


class ModelInferenceService(Protocol):
    """The Host service includes its native Inference identity for diagnostics."""

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        inference_id: OperationId | None = None,
        calls: ProviderCallLog | None = None,
    ) -> Result[ModelCompletion, ProviderError]: ...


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
    ) -> ModelInferenceService: ...

    def invalidate(self) -> None: ...

    async def prepare(
        self,
        model_name: str | None,
        *,
        chain: ContributionOwnerChain,
    ) -> ModelInferenceService: ...


__all__ = ["LLMRegistryPort", "ModelInferenceService"]
