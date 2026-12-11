"""Recorded Steps that carry a namespace observation, and their revalidation.

A settled Step records the namespace its code left behind. Storing that Step
serializes the observation, so a Context whose Steps carry one is what a
commit's storage cost is measured against.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import AgentDataPlaneVariable
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.run.projections import StepProjection


def namespace_observation(
    *, variables: int, excerpt_bytes: int
) -> StepNamespaceObservation:
    """An observation of `variables` names, each with an excerpt of that size."""

    excerpt = "x" * excerpt_bytes
    return StepNamespaceObservation(
        functions=(),
        handles=(),
        variables=tuple(
            AgentDataPlaneVariable(
                public_path=f"value_{index}",
                value_type="str",
                bounded_value_excerpt=excerpt,
                estimated_bytes=excerpt_bytes,
            )
            for index in range(variables)
        ),
        variable_memory_total_bytes=variables * excerpt_bytes,
    )


def with_observed_namespaces(
    state: ContextState, *, variables: int, excerpt_bytes: int
) -> ContextState:
    """Give every settled Step's execution its own namespace observation."""

    observation = namespace_observation(
        variables=variables, excerpt_bytes=excerpt_bytes
    )
    return state.model_copy(
        update={
            "steps": tuple(
                step
                if step.execution is None
                else step.model_copy(
                    update={
                        "execution": step.execution.model_copy(
                            update={"namespace_observation": observation}
                        )
                    }
                )
                for step in state.steps
            )
        }
    )


def with_revalidated_steps(state: ContextState) -> ContextState:
    """Replace every Step with an equal new object, as full validation does.

    `StepProjection` revalidates its instances, so validating a whole Context
    state rebuilds each Step while keeping each Step's execution record.
    """

    return state.model_copy(
        update={
            "steps": tuple(StepProjection.model_validate(step) for step in state.steps)
        }
    )


__all__ = [
    "namespace_observation",
    "with_observed_namespaces",
    "with_revalidated_steps",
]
