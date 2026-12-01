"""Indexed evidence for a Run attempt's progress verdict and maintenance cadence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.models import AttemptOrdinal, StepProgress
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import RunId, StepId


@dataclass(frozen=True, slots=True)
class AttemptProgress:
    steps: tuple[StepId, ...] = ()
    latest: StepProgress | None = None
    observations: frozenset[str] = frozenset()
    namespace: StepNamespaceObservation | None = None

    def recorded(self, step: StepProjection) -> AttemptProgress:
        terminal = step.terminal
        if terminal is None:
            return self
        progress = terminal.progress
        observations = self.observations
        if progress is None:
            observations = frozenset()
        elif progress.new_input or progress.state_changed:
            observations = frozenset((progress.observation_digest,))
        elif progress.observation_digest not in observations:
            observations = observations | {progress.observation_digest}
        execution = step.execution
        namespace = None if execution is None else execution.namespace_observation
        return AttemptProgress(
            steps=(*self.steps, step.step_id),
            latest=progress,
            observations=observations,
            namespace=self.namespace if namespace is None else namespace,
        )


_EMPTY_ATTEMPT = AttemptProgress()


@dataclass(frozen=True, slots=True)
class StepProgressHistory:
    attempts: Mapping[tuple[RunId, AttemptOrdinal], AttemptProgress] = field(
        default_factory=dict
    )
    normal_since_maintenance: tuple[StepId, ...] = ()

    def of_attempt(self, run_id: RunId, attempt: AttemptOrdinal) -> AttemptProgress:
        return self.attempts.get((run_id, attempt), _EMPTY_ATTEMPT)

    def recorded(self, step: StepProjection) -> StepProgressHistory:
        if step.terminal is None:
            return self
        if step.mode is StepMode.MAINTENANCE:
            return replace(self, normal_since_maintenance=())
        if step.mode is not StepMode.NORMAL:
            return self
        key = (step.run_id, step.attempt)
        return StepProgressHistory(
            attempts={**self.attempts, key: self.of_attempt(*key).recorded(step)},
            normal_since_maintenance=(*self.normal_since_maintenance, step.step_id),
        )

    @classmethod
    def from_steps(cls, steps: tuple[StepProjection, ...]) -> StepProgressHistory:
        attempts: dict[tuple[RunId, AttemptOrdinal], AttemptProgress] = {}
        normal: list[StepId] = []
        for step in steps:
            if step.terminal is None:
                continue
            if step.mode is StepMode.MAINTENANCE:
                normal.clear()
            elif step.mode is StepMode.NORMAL:
                key = (step.run_id, step.attempt)
                attempts[key] = attempts.get(key, _EMPTY_ATTEMPT).recorded(step)
                normal.append(step.step_id)
        return cls(attempts=attempts, normal_since_maintenance=tuple(normal))
