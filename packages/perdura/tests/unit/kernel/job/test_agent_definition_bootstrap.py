from __future__ import annotations

from importlib import resources
from string import Template

import pytest
import yaml
from helpers.long_context_history import long_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.agent_context import AgentDefinition
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.tool.bounds import DeclaredBound
from perdura.abi.tool.catalog import project_callable_capabilities
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.infra.runtime.execution.production_factories import (
    ContextAgentProjectionResolver,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import load_agent_definition
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.instruction_parameters import (
    fill_instruction_parameters,
    instruction_bounds,
    instruction_parameters,
)
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.projections import StepProjection


async def _unexpected_data_plane(
    state: ContextState,
    step: StepProjection,
    filesystem: ContextFilesystemProjection,
    settings: ExecutionSettings,
):
    raise AssertionError(
        f"data plane not expected: {state!r} {step!r} {filesystem!r} {settings!r}"
    )


async def _unexpected_message_memory_recall(
    state: ContextState,
    step: StepProjection,
    messages: tuple[AgentVisibleMessage, ...],
) -> tuple[AgentVisibleMessage, ...]:
    raise AssertionError(
        f"message memory recall not expected: {state!r} {step!r} {messages!r}"
    )


def _instruction_file(name: str) -> dict[str, object]:
    resource = resources.files("perdura.kernel.execution").joinpath(name)
    payload = yaml.safe_load(resource.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_kernel_loads_one_closed_typed_base_instruction() -> None:
    definition = load_agent_definition(step_compute_seconds=60.0)
    payload = _instruction_file("agent_definition.yaml")

    assert isinstance(definition, AgentDefinition)
    source = payload["base_instruction"]
    assert isinstance(source, str)
    assert definition.base_instructions == (
        Template(source).substitute(instruction_parameters(step_compute_seconds=60.0)),
    )
    assert definition.capability_instruction == payload.get(
        "capability_instruction", ""
    )
    assert definition.module_order == tuple(payload["module_order"])


def test_base_instruction_has_its_five_chapters_in_order() -> None:
    instruction = load_agent_definition(step_compute_seconds=60.0).base_instructions[0]
    headings = [
        line[1:-1]
        for line in instruction.splitlines()
        if line.startswith("[") and line.endswith("]")
    ]

    assert headings == ["Identity", "Filesystem", "Model", "Harness", "Context"]


def _instruction_constant_bounds() -> tuple[DeclaredBound, ...]:
    return tuple(
        bound
        for bound in instruction_bounds(step_compute_seconds=60.0)
        if bound.name != "step_compute_seconds"
    )


@pytest.mark.parametrize(
    "bound",
    _instruction_constant_bounds(),
    ids=lambda bound: bound.name,
)
def test_a_changed_bound_changes_the_loaded_instruction(
    monkeypatch: pytest.MonkeyPatch, bound: DeclaredBound
) -> None:
    before = load_agent_definition(step_compute_seconds=60.0).base_instructions[0]
    current = getattr(bound.module, bound.attribute)

    monkeypatch.setattr(bound.module, bound.attribute, current + 7)
    after = load_agent_definition(step_compute_seconds=60.0).base_instructions[0]

    assert after != before
    assert len(after.splitlines()) == len(before.splitlines())


def test_the_step_compute_deadline_given_at_load_is_the_one_stated() -> None:
    shorter = load_agent_definition(step_compute_seconds=41.0)
    longer = load_agent_definition(step_compute_seconds=97.0)

    assert shorter.base_instructions != longer.base_instructions
    assert [len(item.splitlines()) for item in shorter.base_instructions] == [
        len(item.splitlines()) for item in longer.base_instructions
    ]


def test_every_declared_bound_is_stated_and_no_placeholder_is_left() -> None:
    payload = _instruction_file("agent_definition.yaml")
    source = payload["base_instruction"]
    assert isinstance(source, str)
    loaded = load_agent_definition(step_compute_seconds=60.0).base_instructions[0]

    assert set(Template(source).get_identifiers()) == set(
        instruction_parameters(step_compute_seconds=60.0)
    )
    assert Template(loaded).get_identifiers() == []


def test_an_undeclared_placeholder_refuses_the_load() -> None:
    with pytest.raises(ValueError, match="undeclared"):
        fill_instruction_parameters(
            (_all_declared_placeholders() + " ${a_bound_nobody_declared}",),
            owner="test",
            step_compute_seconds=60.0,
        )


def test_a_declared_bound_no_text_states_refuses_the_load() -> None:
    with pytest.raises(ValueError, match="unused"):
        fill_instruction_parameters(
            ("A text that states no bound.",), owner="test", step_compute_seconds=60.0
        )


def _all_declared_placeholders() -> str:
    return " ".join(
        f"${{{name}}}" for name in instruction_parameters(step_compute_seconds=60.0)
    )


def test_bootstrap_resolver_adds_dynamic_disclosure_without_mutating_base() -> None:
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    run = state.runs[-1]
    step = state.steps[-1]
    resolver = ContextAgentProjectionResolver(
        run=run,
        handle_classes=HandleClassRegistry(),
        tool_docs_snapshot_resolver=lambda _state, _step: ToolDocsSnapshot(),
        data_plane_resolver=_unexpected_data_plane,
        message_memory_recall_resolver=_unexpected_message_memory_recall,
        guide_registry=MessageGuideContributionRegistry(),
        excluded_guide_owners_resolver=lambda _state, _step: frozenset(),
        step_compute_seconds=60.0,
    )

    definition = resolver.definition(state=state, step=step)

    assert definition.base_instructions == (
        load_agent_definition(step_compute_seconds=60.0).base_instructions
    )
    # An empty ToolDocsSnapshot still projects the one global Handle Protocol
    # minimum-contract block: it is a fixed baseline, not data-dependent.
    assert definition.capabilities == project_callable_capabilities(ToolDocsSnapshot())
