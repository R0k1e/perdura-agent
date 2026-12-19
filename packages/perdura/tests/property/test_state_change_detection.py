"""Real namespace values survive observation and prompt state projection."""

from __future__ import annotations

import ast

from helpers.long_context_history import long_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneSectionKind,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    render_agent_prompt,
)
from perdura.kernel.execution.step_prompt_record import (
    recorded_definition_segment,
    recorded_state_segment,
)
from perdura.primitive.identities import OccurredAt, StepId, StepSeq


@given(
    before_values=st.lists(st.integers(-1000, 1000), max_size=10),
    after_values=st.lists(st.integers(-1000, 1000), max_size=10),
)
def test_variable_changed_matches_exactly_the_documented_field_set(
    before_values: list[int], after_values: list[int]
) -> None:
    """Equal values stay quiet; changed values reach the prompt intact."""
    run = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[0]
    context_id = run.invocation.context_id
    run_id = run.invocation.run_id
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir="/workspace",
            context_id=context_id,
            run_id=run_id,
            runtime_identity=f"{context_id}:{run_id}",
        ),
        kernel_ns={"__builtins__": __builtins__},
    )
    context = AgentContext(
        definition=AgentDefinition(base_instructions=("Inspect the values.",)),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=context_id, instructions="Inspect values"
            ),
            skills=(),
            timezone_policy=TimezonePolicy(user_timezone="UTC"),
        ),
        visible_messages=(),
    )
    policy = AgentPromptWindowPolicy(
        observation_window=32,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    namespace["v"] = before_values
    before = namespace.observe_data_plane(
        step_id=StepId("before"),
        value_limit=4096,
        hard_limit_bytes=1_000_000,
        top_n=100,
    )
    anchor = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=policy,
        namespace=before,
        run_started_at=OccurredAt(1.0),
    )
    retained = AgentGenerationTurn(
        step_id=StepId("before"),
        step_index=StepSeq(0),
        mailbox_content=anchor.current_mailbox_content,
        completion=None,
        definition=recorded_definition_segment(anchor),
        state=recorded_state_segment(anchor),
    )
    namespace["v"] = after_values
    after = namespace.observe_data_plane(
        step_id=StepId("after"),
        value_limit=4096,
        hard_limit_bytes=1_000_000,
        top_n=100,
    )
    current = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(1),
        prior_turns=(retained,),
        window_policy=policy,
        namespace=after,
        run_started_at=OccurredAt(1.0),
    )
    state = current.current_state
    assert state is not None
    variables = [
        section
        for section in state.sections
        if section.kind is AgentDataPlaneSectionKind.VARIABLES
    ]
    if before_values == after_values:
        assert variables == []
    else:
        assert len(variables) == 1
        assignments = [
            node
            for node in ast.parse(variables[0].body).body
            if isinstance(node, ast.AnnAssign)
        ]
        assert len(assignments) == 1
        assert isinstance(assignments[0].target, ast.Name)
        assert assignments[0].target.id == "v"
        assert assignments[0].value is not None
        assert ast.literal_eval(assignments[0].value) == after_values
