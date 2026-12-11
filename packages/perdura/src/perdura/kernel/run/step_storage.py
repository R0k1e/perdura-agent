"""Stored execution evidence and hydration from exact earlier Step captures."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.json import JsonValue
from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from perdura.kernel.execution.models import StepExecutionFacts, StepExecutionRecord
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.execution.step_observation_delta import (
    ObservationDelta,
    ObservationSnapshot,
    StepObservationWires,
    decode_observation,
    observation_wire,
)
from perdura.kernel.messaging.json_codec import parse_json_value
from perdura.kernel.run.messages import StepExitFacts, StepExitRecorded
from perdura.kernel.run.projections import StepProjection, StepProjectionFacts
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import MessageId

# The stored observation wires of each live execution record, built once. A
# commit plans the record of every Step inside the span where the previous and
# resulting Step tuples stop holding the same objects; a full revalidation of
# the Context state rebuilds each StepProjection but keeps its execution record,
# so the wires of an unchanged Step are read here instead of serializing its
# whole namespace observation again on the event loop.
_SNAPSHOT_WIRES: DerivedIndex[StepExecutionRecord, StepObservationWires] = (
    DerivedIndex()
)


def encode_step_observations(
    execution: StepExecutionRecord,
    previous: tuple[MessageId, StepExecutionRecord] | None,
) -> StepExecutionRecord:
    if previous is None:
        return execution
    identity, prior = previous
    prior_wires = _wires(prior)
    namespace = observation_wire(
        _namespace(execution),
        (identity, _namespace(prior), prior_wires.namespace),
    )
    runtime = observation_wire(
        execution.runtime_context.data,
        (identity, prior.runtime_context.data, prior_wires.runtime),
    )
    if isinstance(namespace, ObservationSnapshot) and isinstance(
        runtime, ObservationSnapshot
    ):
        return execution
    return execution.model_copy(
        update={
            "observation_wires": StepObservationWires(
                namespace=namespace, runtime=runtime
            )
        }
    )


def _namespace(execution: StepExecutionRecord) -> JsonValue:
    value = execution.namespace_observation
    return None if value is None else parse_json_value(value.model_dump_json())


def _wires(execution: StepExecutionRecord) -> StepObservationWires:
    if execution.observation_wires is not None:
        return execution.observation_wires
    return _SNAPSHOT_WIRES.of(execution, lambda: _snapshot_wires(execution))


def _snapshot_wires(execution: StepExecutionRecord) -> StepObservationWires:
    return StepObservationWires(
        namespace=ObservationSnapshot(value=_namespace(execution)),
        runtime=ObservationSnapshot(value=execution.runtime_context.data),
    )


class StoredStepExecution(StepExecutionFacts):
    observations: StepObservationWires

    @classmethod
    def from_execution(
        cls, execution: StepExecutionRecord | None
    ) -> StoredStepExecution | None:
        if execution is None:
            return None
        return cls.model_construct(
            **{
                name: getattr(execution, name)
                for name in StepExecutionFacts.model_fields
            },
            observations=_wires(execution),
        )

    def hydrate(
        self, resolve: Callable[[MessageId], StepExecutionRecord]
    ) -> StepExecutionRecord:
        namespace_wire = self.observations.namespace
        runtime_wire = self.observations.runtime
        namespace_base = (
            resolve(namespace_wire.base)
            if isinstance(namespace_wire, ObservationDelta)
            else None
        )
        runtime_base = (
            resolve(runtime_wire.base)
            if isinstance(runtime_wire, ObservationDelta)
            else None
        )
        namespace = decode_observation(
            namespace_wire,
            before=None if namespace_base is None else _namespace(namespace_base),
            previous=None
            if namespace_base is None
            else _wires(namespace_base).namespace,
        )
        runtime = decode_observation(
            runtime_wire,
            before=None if runtime_base is None else runtime_base.runtime_context.data,
            previous=None if runtime_base is None else _wires(runtime_base).runtime,
        )
        is_delta = namespace_base is not None or runtime_base is not None
        return StepExecutionRecord.model_validate(
            {
                **{
                    name: getattr(self, name)
                    for name in StepExecutionFacts.model_fields
                },
                "namespace_observation": None
                if namespace is None
                else StepNamespaceObservation.model_validate(namespace),
                "runtime_context": RecordedStepRuntimeContext(data=runtime),
                "observation_wires": self.observations if is_delta else None,
            },
            context=INTERNAL_REVALIDATION_CONTEXT,
        )


class StoredStepExit(StepExitFacts):
    execution: StoredStepExecution | None

    @classmethod
    def from_exit(cls, message: StepExitRecorded) -> StoredStepExit:
        return cls.model_construct(
            **{name: getattr(message, name) for name in StepExitFacts.model_fields},
            execution=StoredStepExecution.from_execution(message.execution),
        )

    def hydrate(
        self, resolve: Callable[[MessageId], StepExecutionRecord]
    ) -> StepExitRecorded:
        return StepExitRecorded.model_validate(
            {
                **{name: getattr(self, name) for name in StepExitFacts.model_fields},
                "execution": None
                if self.execution is None
                else self.execution.hydrate(resolve),
            },
            context=INTERNAL_REVALIDATION_CONTEXT,
        )


class StoredStepProjection(StepProjectionFacts):
    execution: StoredStepExecution | None = None

    @classmethod
    def from_step(cls, step: StepProjection) -> StoredStepProjection:
        return cls.model_construct(
            **{name: getattr(step, name) for name in StepProjectionFacts.model_fields},
            execution=StoredStepExecution.from_execution(step.execution),
        )

    def hydrate(
        self, resolve: Callable[[MessageId], StepExecutionRecord]
    ) -> StepProjection:
        return StepProjection.model_validate(
            {
                **{
                    name: getattr(self, name)
                    for name in StepProjectionFacts.model_fields
                },
                "execution": None
                if self.execution is None
                else self.execution.hydrate(resolve),
            },
            context=INTERNAL_REVALIDATION_CONTEXT,
        )
