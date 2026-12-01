"""A Task whose Steps share no Python execution residency.

The complete runtime binds one residency to one Task attempt and every Step of
that attempt runs in it, which is what makes a value defined in one Step
readable in the next. This is the named alternative behind the same
`LiveStepExecutionFactory` seam: the residency is built for one Step and closed
with it, so no value, function or resource Handle can survive into another
Step (NAMESPACE-001).

Discarding the whole residency is chosen over resetting the interpreter inside
a kept one, and the reason is what the contract asks for: a reset is a claim
about which names were cleared, while a residency that no longer exists carries
nothing by construction. The plan left this choice to the tracing pass; this is
the answer, and it costs one sandbox start per Step, which is the cost of the
configuration rather than a defect of it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.infra.runtime.execution.python_runtime_factory import (
    LiveStepExecutionFactory,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.execution.committed_step_executor import (
    CommittedStepExecution,
    LiveStepExecution,
)
from perdura.kernel.execution.directives import RunActivation, StepExecutionReport
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.primitive.identities import MessageId

_NO_INTERPRETER = (
    "this run shares no interpreter between the Steps of a Task, so it holds "
    "no namespace to carry across one"
)


class FreshPerStepLiveExecution:
    """One Task attempt whose every Step gets an execution residency of its own."""

    def __init__(self, build_residency: Callable[[], LiveStepExecution]) -> None:
        self._build_residency = build_residency

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        residency = self._build_residency()
        try:
            return await residency.run(
                execution,
                execution_deadline=execution_deadline,
            )
        finally:
            # Unconditional: a Step that raised, timed out or was cancelled
            # leaves no residency behind either, which is what keeps the next
            # Step's interpreter fresh even on the failure paths.
            await residency.close()

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None:
        raise RuntimeError(
            f"FreshPerStepLiveExecution.shown_namespace: {_NO_INTERPRETER}"
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        raise RuntimeError(
            f"FreshPerStepLiveExecution.dump_namespace: {_NO_INTERPRETER}"
        )

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        del payload, source_step_terminal_message_id
        del expected_step_terminal_message_id, environment_replaced
        raise RuntimeError(
            f"FreshPerStepLiveExecution.restore_namespace: {_NO_INTERPRETER}"
        )

    def start_without_namespace(
        self,
        *,
        expected_step_terminal_message_id: MessageId | None,
        environment_replaced: bool,
    ) -> None:
        del expected_step_terminal_message_id, environment_replaced
        raise RuntimeError(
            f"FreshPerStepLiveExecution.start_without_namespace: {_NO_INTERPRETER}"
        )

    async def close(self) -> None:
        """Nothing outlives a Step here, so closing the attempt closes nothing.

        Each Step's own residency was already closed by `run`; there is no
        second owner of it to release.
        """

        return None


@dataclass(frozen=True)
class FreshPerStepLiveExecutionFactory:
    """Defer the residency this Task's Steps would have shared to each Step."""

    build_residency: LiveStepExecutionFactory

    def __call__(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> LiveStepExecution:
        return FreshPerStepLiveExecution(
            lambda: self.build_residency(
                instance_root=instance_root,
                activation=activation,
                filesystem=filesystem,
            )
        )


__all__ = [
    "FreshPerStepLiveExecution",
    "FreshPerStepLiveExecutionFactory",
]
