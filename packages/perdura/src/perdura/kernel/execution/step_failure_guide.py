"""Case-specific recovery guidance for one failed Step.

The report states the failure once. Only the failing call's contract is
expanded; unrelated callables in the same code are not failure guidance.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.tool.catalog import resident_callable_names
from perdura.abi.tool.documentation_snapshot import (
    resolve_callable_contract,
    resolve_recorded_call_name,
    undisclosed_reference_guides,
)
from perdura.kernel.execution.models import (
    StepError,
)
from perdura.kernel.execution.return_contract import (
    RETURN_CONTRACT_REJECTION_LOCATION,
)
from perdura.kernel.execution.step_sentences import StepSentence, step_sentence
from perdura.kernel.run.boundary_refusal_guide import boundary_refusal_guides

STEP_FAILURE_GUIDE_RULE = (
    "Runs for a failed step.report. The refusal body states boundary options; "
    "the guide adds no duplicate signature list. Parse, import, pending-result "
    "and compute-deadline cases explain what ran and what remains usable. "
    "Other failures expand only the failing call's current contract when it "
    "is not already stated by its tool result."
)


RETURN_CONTRACT_GUIDE = (
    "The returned value does not match this Context's return shape. The error "
    "states the rejected fields. Judge the corrected value against "
    "the goal, then return the corrected value."
)


def step_failure_guides(
    error: StepError,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Every next call one correctable Step failure already determines."""

    if error.location == RETURN_CONTRACT_REJECTION_LOCATION:
        return (RETURN_CONTRACT_GUIDE,)
    refusal = error.boundary_refusal
    if refusal is not None:
        # POLICY-REFUSAL-001 as HOLD-003 reshapes it: the named WorkItems and
        # their admitted calls come from the refusal's own typed statement,
        # not from the location string.
        return boundary_refusal_guides(refusal, context.tool_docs_snapshot)
    invoked_name = error.invoked_name
    # An error discloses only its failing call, not unrelated calls in the Step.
    undisclosed: tuple[str, ...] = ()
    sentence = error.agent_sentence
    if error.location == "LiveAgentStepExecution.run.parse_completion":
        return (step_sentence(StepSentence.PARSE_GUIDE),)
    work_available = (
        context.tool_docs_snapshot is not None
        and "work" not in context.tool_docs_snapshot.withdrawn_modules
    )
    if "ModuleNotFoundError" in sentence:
        waiting = (
            " With an active WorkItem, register item.wait(install_handle, timeout=...) "
            "before suspending."
            if work_available
            else " Read the install result after a later message wakes you."
        )
        return (
            "The import failed. "
            'me.packages.install("distribution-name") '
            "installs Python packages; "
            "the distribution name may differ from the import name. Import once "
            f"its install Handle is ready.{waiting}",
        )
    # The uncaught sentence is the pending Handle's own text. That text does
    # not carry the class name, because the failure is an expected sentence.
    # The caught body starts with the same words, so both surfaces match here.
    if "HandleNotReady" in sentence or sentence.startswith("This Handle is not ready"):
        return (
            (
                "The result is not ready; it arrives as a handle.ready item. "
                "You can do independent work in this Step, or register "
                "item.wait(handle, timeout=...) on an active WorkItem and suspend."
            )
            if work_available
            else (
                "The result is not ready. Completion does not start the next Step. "
                "Read it again after await suspend(timeout=...) or after a message."
            ),
        )
    keeps_names = (
        context.tool_docs_snapshot is None
        or "runtime.namespace" not in context.tool_docs_snapshot.withdrawn_modules
    )
    bindings = (
        "Names bound before the exception remain available. "
        if keeps_names
        else "Names are not retained across Steps in this Context. "
    )
    if error.location == "LiveAgentStepExecution.run.execute.stopped":
        snapshot = context.tool_docs_snapshot
        computation = (
            "Split computation across Steps, or run long computation through shell. "
            if snapshot is not None
            and resolve_callable_contract(snapshot, "shell.new_session") is not None
            else "Split computation across Steps. "
        )
        return (
            f"StepDeadlineExceeded stopped this Step. {bindings}Later statements did not run. "
            f"{computation}Observe external effects before repeating them.",
        )
    if error.location.startswith("agent_code:") and not error.return_not_taken:
        undisclosed = (
            f"Statements before the exception ran; later statements did not run. {bindings}"
            "Inspect the error and actual "
            "external state before repeating an effect. You can correct the request, "
            "retry it, or use another available tool or source.",
        )

    if invoked_name is None:
        return undisclosed
    if error.stated_by_tool_result:
        # EXPFAIL-GUIDE-001: the failing call's tool result row states the failure
        # and carries its own next-call guide, so this guide would only name the
        # bare call the Agent just wrote.
        return undisclosed
    snapshot = context.tool_docs_snapshot
    # `invoked_name` is `StepError.invoked_name` (`ToolCallRecord.tool_name` as
    # tracked): a Handle method's own tool_name is recorded in the internal
    # `visible_prefix.method` form, not the `HandleType.method` spelling
    # `resolve_callable_contract` (and so `render_next_call_guide`) expects, so
    # a failed tracked Handle-method call would otherwise always resolve to
    # nothing and be misreported as "not a registered callable". Resolving it
    # here first, before either branch below, fixes that for both.
    resolved_name = (
        resolve_recorded_call_name(snapshot, invoked_name)
        if snapshot is not None
        else None
    ) or invoked_name
    if (
        snapshot is not None
        and resolve_callable_contract(snapshot, resolved_name) is not None
    ):
        # Reuse the declared contract renderer, narrowed to the failing call.
        # Already expanded resident calls need no second copy.
        contracts = undisclosed_reference_guides(
            (resolved_name,), snapshot, resident=resident_callable_names(snapshot)
        )
        return (*contracts, *undisclosed)
    if snapshot is None:
        return undisclosed
    # REJECTION-CONTRACT-002: the name resolves to nothing: name no candidate
    # callable and state exactly one recovery.
    module = _owning_module(resolved_name)
    info_call = f"await man({module!r})" if module else "await man()"
    return (
        f"{resolved_name!r} is not a registered callable. Call "
        f"{info_call} to discover its module's current contracts.",
        *undisclosed,
    )


def _owning_module(invoked_name: str) -> str | None:
    module, separator, remainder = invoked_name.rpartition(".")
    return module if separator and remainder else None


__all__ = ["STEP_FAILURE_GUIDE_RULE", "step_failure_guides"]
