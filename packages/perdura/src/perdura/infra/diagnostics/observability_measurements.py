"""Pure Step observation derivation for the observability plugin."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
)
from perdura.abi.observability import (
    ContextObservationView,
    MailboxObservationView,
    NamespaceCategoryView,
    NamespaceObservationView,
    StepObservationView,
    StepResourceObservationView,
    StepTerminalObservationView,
    StepTimingObservationView,
    StepToolsObservationView,
    StepUsageObservationView,
    TelemetryAvailabilityView,
    TextSizeDeltaView,
    TextSizeView,
    ToolTotalsView,
    UsageTotalsView,
)
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.diagnostics.observation_totals import ToolContributions
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_agent_data_plane_namespace_sections,
)
from perdura.kernel.execution.agent_prompt_rendering import (
    AgentVisibleMessageRenderedSections,
    render_agent_visible_message_sections,
)
from perdura.kernel.execution.observation_deltas import TextSizeDelta
from perdura.kernel.execution.observation_deltas import (
    text_size_delta as _kernel_text_size_delta,
)
from perdura.kernel.execution.prompt_composition import (
    prompt_composition_deltas,
    provider_messages_size_delta,
)
from perdura.kernel.execution.usage import (
    operation_duration_ms,
    recorded_tool_calls,
    step_execution_ms,
    total_usage,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import ValidationError

type ModelIdentityResolver = Callable[[str], tuple[str, str]]


def _size_delta_view(delta: TextSizeDelta) -> TextSizeDeltaView:
    return TextSizeDeltaView(
        current=TextSizeView(
            characters=delta.current.characters,
            utf8_bytes=delta.current.utf8_bytes,
        ),
        character_delta=delta.character_delta,
        utf8_byte_delta=delta.utf8_byte_delta,
    )


def text_size_delta(current: str, previous: str) -> TextSizeDeltaView:
    return _size_delta_view(_kernel_text_size_delta(current, previous))


def build_step_observations(
    *,
    context_id: ContextId,
    state: ContextState,
    run_id: str,
    resolve_model_identity: ModelIdentityResolver,
    prompts: Mapping[StepId, AgentPromptSnapshot | None],
) -> tuple[StepObservationView, ...]:
    """One observation per Step of this Run, over prompts read from history.

    The prompt itself is not Context state: `prompts` is what the caller resolved
    through the one cold port, keyed by Step, and this fold stays the pure
    function it was.
    """

    steps = state.steps_of(RunId(run_id))
    identities: dict[str, tuple[str, str]] = {}

    def resolve_once(model_id: str) -> tuple[str, str]:
        # One resolution per model a Run used, not one per Step.
        if model_id not in identities:
            identities[model_id] = resolve_model_identity(model_id)
        return identities[model_id]

    observations: list[StepObservationView] = []
    previous_snapshot: AgentPromptSnapshot | None = None
    for step in steps:
        decision = state.operations.decision_of(step.step_id)
        snapshot = prompts.get(step.step_id)
        observations.append(
            step_observation(
                context_id=context_id,
                state=state,
                step=step,
                decision=decision,
                snapshot=snapshot,
                previous_snapshot=previous_snapshot,
                resolve_model_identity=resolve_once,
            )
        )
        if snapshot is not None:
            previous_snapshot = snapshot
    return tuple(observations)


def usage_totals(steps: tuple[StepObservationView, ...]) -> UsageTotalsView:
    return usage_totals_of(
        tuple(step.usage for step in steps if step.usage is not None)
    )


def usage_totals_of(usages: tuple[StepUsageObservationView, ...]) -> UsageTotalsView:
    """The totals of these Step usages, in the order given."""

    totals = total_usage(tuple(_observed_usage_metrics(item) for item in usages))
    # UsageTotalsView's fields are required (its own `int = Field(ge=0)`
    # contract predates Optional token fields); a component no contributing
    # Step reported reads as 0 in this display aggregate, while the canonical
    # per-Step UsageMetrics stays the honest None.
    return UsageTotalsView(
        input_tokens=totals.input_tokens or 0,
        cached_input_tokens=totals.cached_input_tokens or 0,
        cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        uncached_input_tokens=totals.uncached_input_tokens or 0,
        output_tokens=totals.output_tokens or 0,
        realized_hit_step_count=sum(1 for item in usages if item.realized_cache_hit),
        cache_hit_rate=totals.cache_hit_rate or 0.0,
        total_cost=totals.total_cost,
        cost_basis=totals.cost_basis,
    )


def _observed_usage_metrics(usage: StepUsageObservationView) -> UsageMetrics:
    # A Step observation carries no total_tokens and UsageTotalsView reports
    # none, so summing these has nothing to lose.
    return UsageMetrics(
        input_tokens=usage.input_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        cache_write_input_tokens=usage.cache_write_input_tokens,
        output_tokens=usage.output_tokens,
        total_cost=usage.total_cost,
        cost_basis=usage.cost_basis,
    )


def tool_statistics(tool_calls: tuple[ToolCallRecord, ...]) -> ToolTotalsView:
    totals = ToolContributions()
    totals.add(tool_calls)
    return totals.view()


def tool_totals(
    state: ContextState,
    *,
    run_id: RunId | None = None,
) -> ToolTotalsView:
    return tool_statistics(recorded_tool_calls(state, run_id=run_id))


def step_observation(
    *,
    context_id: ContextId,
    state: ContextState,
    step: StepProjection,
    decision: OperationRecord | None,
    snapshot: AgentPromptSnapshot | None,
    previous_snapshot: AgentPromptSnapshot | None,
    resolve_model_identity: ModelIdentityResolver,
) -> StepObservationView:
    terminal = step.terminal
    return StepObservationView(
        context_id=context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        step_seq=int(step.seq),
        terminal=StepTerminalObservationView(
            kind=None if terminal is None else terminal.kind.value,
            error_category=(
                None
                if terminal is None or terminal.error is None
                else terminal.error.category.value
            ),
            error_summary=(
                None
                if terminal is None or terminal.error is None
                else terminal.error.developer.summary
            ),
            error_location=(
                None
                if terminal is None or terminal.error is None
                else terminal.error.location
            ),
        ),
        context=_context_observation(snapshot, previous_snapshot),
        namespace=_namespace_observation(snapshot, previous_snapshot),
        mailbox=_mailbox_observation(snapshot, previous_snapshot),
        usage=_usage_observation(decision, snapshot, resolve_model_identity),
        tools=_tools_observation(state, step),
        timing=StepTimingObservationView(
            inference_ms=(
                None if decision is None else operation_duration_ms(decision)
            ),
            execution_ms=step_execution_ms(step),
        ),
        resources=StepResourceObservationView(),
        telemetry=TelemetryAvailabilityView(retained=False),
    )


def _context_observation(
    snapshot: AgentPromptSnapshot | None,
    previous: AgentPromptSnapshot | None,
) -> ContextObservationView | None:
    if snapshot is None:
        return None
    composition = prompt_composition_deltas(snapshot, previous)
    return ContextObservationView(
        static_prompt=_size_delta_view(composition.static_prompt),
        data_plane=_size_delta_view(composition.data_plane),
        retained_history=_size_delta_view(composition.retained_history),
        current_mailbox=_size_delta_view(composition.current_mailbox),
        provider_messages=_size_delta_view(
            provider_messages_size_delta(snapshot, previous)
        ),
    )


def _namespace_observation(
    snapshot: AgentPromptSnapshot | None,
    previous: AgentPromptSnapshot | None,
) -> NamespaceObservationView | None:
    if snapshot is None:
        return None
    namespace = snapshot.namespace_observation
    if namespace is None:
        return NamespaceObservationView(available=False)
    previous_namespace = None if previous is None else previous.namespace_observation
    current_rendered = render_agent_data_plane_namespace_sections(namespace)
    previous_rendered = (
        None
        if previous_namespace is None
        else render_agent_data_plane_namespace_sections(previous_namespace)
    )
    return NamespaceObservationView(
        available=True,
        functions=_namespace_category(
            len(namespace.functions),
            current_rendered.functions,
            0 if previous_namespace is None else len(previous_namespace.functions),
            "" if previous_rendered is None else previous_rendered.functions,
        ),
        handles=_namespace_category(
            len(namespace.handles),
            current_rendered.handles,
            0 if previous_namespace is None else len(previous_namespace.handles),
            "" if previous_rendered is None else previous_rendered.handles,
        ),
        variables=_namespace_category(
            len(namespace.variables),
            current_rendered.variables,
            0 if previous_namespace is None else len(previous_namespace.variables),
            "" if previous_rendered is None else previous_rendered.variables,
        ),
    )


def _namespace_category(
    current_count: int,
    current_rendered: str,
    previous_count: int,
    previous_rendered: str,
) -> NamespaceCategoryView:
    return NamespaceCategoryView(
        count=current_count,
        count_delta=current_count - previous_count,
        rendered_size=text_size_delta(current_rendered, previous_rendered),
    )


def _mailbox_sections(
    snapshot: AgentPromptSnapshot | None,
) -> tuple[AgentVisibleMessageRenderedSections, ...]:
    if snapshot is None:
        return ()
    visible_messages = snapshot.current_visible_messages
    if visible_messages is None:
        return ()
    return tuple(
        render_agent_visible_message_sections(
            message,
            policy=snapshot.timezone_policy,
        )
        for message in visible_messages
    )


def _mailbox_observation(
    snapshot: AgentPromptSnapshot | None,
    previous: AgentPromptSnapshot | None,
) -> MailboxObservationView | None:
    if snapshot is None:
        return None
    visible = snapshot.current_visible_messages
    total = text_size_delta(
        snapshot.current_mailbox_content,
        "" if previous is None else previous.current_mailbox_content,
    )
    if visible is None:
        return MailboxObservationView(
            structured_sections_available=False,
            message_count=0,
            source_message_count=len(snapshot.current_inbox_message_ids),
            total=total,
        )
    current_sections = _mailbox_sections(snapshot)
    prior_sections = _mailbox_sections(previous)
    return MailboxObservationView(
        structured_sections_available=True,
        message_count=len(visible),
        source_message_count=len(visible),
        meta=text_size_delta(
            "\n".join(section.meta for section in current_sections),
            "\n".join(section.meta for section in prior_sections),
        ),
        data=text_size_delta(
            "\n".join(section.data for section in current_sections),
            "\n".join(section.data for section in prior_sections),
        ),
        guide=text_size_delta(
            "\n".join(section.guide for section in current_sections),
            "\n".join(section.guide for section in prior_sections),
        ),
        memory=text_size_delta(
            "\n".join(section.memory for section in current_sections),
            "\n".join(section.memory for section in prior_sections),
        ),
        total=total,
    )


def recorded_decision_usage(
    operation: OperationRecord,
) -> tuple[LlmDriverSpec, UsageMetrics] | None:
    """The driver and usage one succeeded decision recorded, or None.

    None for a decision that did not succeed or recorded no argument object.
    """

    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    try:
        driver = LlmDriverSpec.model_validate(arguments.get("driver"))
        completion = ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValidationError as error:
        raise ValueError(
            "observability measurements: succeeded model decision is invalid; "
            f"operation_id={operation.operation_id!r} error={error}"
        ) from error
    return driver, completion.usage


def _usage_observation(
    operation: OperationRecord | None,
    snapshot: AgentPromptSnapshot | None,
    resolve_model_identity: ModelIdentityResolver,
) -> StepUsageObservationView | None:
    if operation is None or snapshot is None:
        return None
    recorded = recorded_decision_usage(operation)
    if recorded is None:
        return None
    driver, usage = recorded
    provider, model_name = resolve_model_identity(str(driver.model_id))
    cache_prefix = agent_prompt_cache_prefix(snapshot)
    return usage_observation_view(
        usage,
        provider=provider,
        model_name=model_name,
        stable_prefix_fingerprint=(
            "" if cache_prefix is None else cache_prefix.directive.fingerprint
        ),
    )


def usage_observation_view(
    usage: UsageMetrics,
    *,
    provider: str,
    model_name: str,
    stable_prefix_fingerprint: str,
) -> StepUsageObservationView:
    # StepUsageObservationView's fields are required; a count this recorded
    # inference did not report reads as 0 in this display observation, while
    # the canonical recorded `completion.usage` stays
    # the honest None.
    return StepUsageObservationView(
        provider=provider,
        model_name=model_name,
        input_tokens=usage.input_tokens or 0,
        cached_input_tokens=usage.cached_input_tokens or 0,
        cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        uncached_input_tokens=usage.uncached_input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_hit_rate=usage.cache_hit_rate or 0.0,
        realized_cache_hit=bool(usage.cached_input_tokens),
        total_cost=usage.total_cost,
        cost_basis=usage.cost_basis,
        stable_prefix_fingerprint=stable_prefix_fingerprint,
    )


def _tools_observation(
    state: ContextState,
    step: StepProjection,
) -> StepToolsObservationView:
    del state
    tool_calls = () if step.execution is None else step.execution.tool_calls
    statistics = tool_statistics(tool_calls)
    return StepToolsObservationView(
        call_count=statistics.call_count,
        succeeded_count=statistics.succeeded_count,
        failed_count=statistics.failed_count,
        by_name=statistics.by_name,
    )


__all__ = [
    "build_step_observations",
    "recorded_decision_usage",
    "step_observation",
    "text_size_delta",
    "tool_statistics",
    "tool_totals",
    "usage_observation_view",
    "usage_totals",
    "usage_totals_of",
]
