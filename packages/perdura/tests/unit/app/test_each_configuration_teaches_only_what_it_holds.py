"""Ablation configuration changes callable and namespace projections."""

from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.ablation_surfaces import (
    WORK_TOOL_MODULE,
    step_namespace_residency,
)
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.execution.agent_projection import (
    AgentDefinition,
    load_agent_definition,
    project_agent_definition,
)
from perdura.kernel.execution.step_namespace_generations import StepNamespaceResidency


@cache
def _snapshot(level: AblationLevel) -> ToolDocsSnapshot:
    return builtin_registry(AblationPolicy(level=level)).build_tool_docs_snapshot()


@cache
def _definition() -> AgentDefinition:
    return load_agent_definition(step_compute_seconds=60.0)


def _static(level: AblationLevel) -> str:
    definition = _definition()
    return "\n".join(
        project_agent_definition(
            base_instructions=definition.base_instructions,
            tool_docs_snapshot=_snapshot(level),
            taught_passages=definition.taught_passages,
        ).base_instructions
    )


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_the_callables_follow_the_components_held(level: AblationLevel) -> None:
    policy = AblationPolicy(level=level)
    snapshot = _snapshot(level)

    assert (WORK_TOOL_MODULE in snapshot.module_docs) is policy.commitment_authority


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_a_configuration_without_a_withdrawal_teaches_the_complete_text(
    level: AblationLevel,
) -> None:
    complete = _static(AblationLevel.FULL)

    assert (_static(level) == complete) is all(
        AblationPolicy(level=level).switch_states().values()
    )


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_only_the_namespace_withdrawal_starts_each_step_fresh(
    level: AblationLevel,
) -> None:
    policy = AblationPolicy(level=level)

    assert (
        step_namespace_residency(policy) is StepNamespaceResidency.FRESH_PER_STEP
    ) is not policy.namespace_persistence
