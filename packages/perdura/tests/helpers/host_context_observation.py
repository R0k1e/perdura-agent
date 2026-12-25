"""Wait on a running Host until a Context reached what a test expects."""

from __future__ import annotations

from collections.abc import Callable

import anyio
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.app.application_services import ApplicationServices
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import active_inference
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId, InferenceAddress

from helpers.context_view import ContextView
from helpers.http_app import on_host_loop
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import NATIVE_REPORT_RETURN_MARKER
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

# A log advance wakes the waiter at once, but a predicate that also reads the
# scripted provider can become true without one. A predicate found true by a
# recheck counts only once the Host is quiet, so the waiter never returns ahead
# of work another Context still has to finish.
_RECHECK_SECONDS = 0.25


def _is_quiet(rows: ContextRows) -> bool:
    return active_inference(rows) is None and not has_open_code(rows)


async def _host_is_quiet(services: ApplicationServices) -> bool:
    """No Context that can act holds a queued or running inference or CodeRun."""

    for entry in services.runtime.state.contexts.entries:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        context_id = entry.intent.context_id
        try:
            # A Context whose owner failed still names what it was doing.
            services.runtime.require_available(context_id)
            quiet = await services.runtime.read(context_id, _is_quiet)
        except ContextRuntimeUnavailableError:
            continue
        if not quiet:
            return False
    return True


# How much of a program a failed wait shows.
_SHOWN_CODE = 200


def describe_context_progress(view: ContextView) -> str:
    """The inferences, the code that has not ended and the open calls."""

    inferences = ", ".join(
        f"{fact.inference_id}={fact.phase.value}(error={fact.error})"
        for fact in view.inference_facts
    )
    code = ", ".join(
        f"{item.code_run_id} has not ended: {item.canonical_code[:_SHOWN_CODE]!r}"
        for item in view.open_code_runs
    )
    calls = ", ".join(
        f"{item.operation_id}={item.phase.value}" for item in view.open_operations
    )
    return f"context={view.record.context_id} inferences=[{inferences}] open code=[{code}] open calls=[{calls}]"


async def wait_for_personal_context(services: ApplicationServices) -> ContextId:
    """Join the Host's exact personal Context provisioning before using it."""
    subscription = services.runtime.subscribe_activity()
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            directory = services.runtime.state.contexts
            while directory.personal_context_id is None:
                await subscription.receive()
                directory = services.runtime.state.contexts
            owner = directory.personal_context_id
            intent = next(
                entry.intent
                for entry in directory.entries
                if entry.intent.context_id == owner
            )
            ready = directory.entry(owner)
            while ready is None or ready.phase is not ContextProvisioningPhase.READY:
                await subscription.receive()
                ready = services.runtime.state.contexts.entry(owner)
            if ready.intent != intent:
                raise RuntimeError("Personal Context provisioning changed its intent")
            return owner
    finally:
        await subscription.aclose()


async def wait_for_context_state(
    state: HostServerState,
    *,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    """Wait until the Context satisfies `predicate`.

    The whole wait, `predicate` included, runs on the loop of the Host.
    """

    return await on_host_loop(
        state.services,
        lambda: _observe_context(
            state.services,
            context=ContextId(context_id),
            predicate=predicate,
            what=what,
        ),
    )


async def _observe_context(
    services: ApplicationServices,
    *,
    context: ContextId,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    runtime = services.runtime
    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    subscription = runtime.subscribe(context)
    try:
        advanced = True
        while True:
            # Its rows answer on once its owner failed, but nothing follows.
            runtime.require_available(context)
            view = await runtime.read(context, ContextView.of)
            if predicate(view) and (advanced or await _host_is_quiet(services)):
                return view
            remaining = deadline - anyio.current_time()
            if remaining <= 0:
                break
            advanced = False
            # product-budget: a recheck interval within the shared backstop above
            with anyio.move_on_after(min(_RECHECK_SECONDS, remaining)):
                await subscription.receive()
                advanced = True
        raise AssertionError(
            f"Context never reached {what} within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; {describe_context_progress(view)}"
        )
    finally:
        await subscription.aclose()


async def wait_for_run_phase(
    state: HostServerState, *, context_id: str, run_id: str, phase: RunPhase
) -> None:
    def observed_phase(view: ContextView) -> RunPhase | None:
        return next(
            (
                fact.phase
                for fact in view.inference_facts
                if fact.inference_id == InferenceAddress(run_id)
            ),
            None,
        )

    view = await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda current: observed_phase(current) is phase
        or observed_phase(current) in SETTLED_PHASES,
        what=f"Inference {run_id} phase {phase.value}",
    )
    if observed_phase(view) is not phase:
        raise AssertionError(
            f"Inference settled before reaching {phase.value}; {describe_context_progress(view)}"
        )


# A Context a test keeps using parks: its code ends, and the scripted model
# answers that CodeRun's settlement with a reply that calls no tool, so the
# inference ends and the Context stays open with nothing running.
PARK_PROGRAM = f"None  # {NATIVE_REPORT_RETURN_MARKER}"


def report_is_open(view: ContextView) -> bool:
    """Whether a script's report runs on, or its Agent is still told of its end."""

    return view.is_told_of_code() or any(
        NATIVE_REPORT_RETURN_MARKER in item.canonical_code
        for item in view.open_code_runs
    )


def parked(view: ContextView) -> bool:
    """Whether an inference ended and nothing runs or waits to run since.

    The end of code that outlived its window asks the Agent once more.
    """

    return (
        any(item.lifecycle is not None for item in view.inferences)
        and view.active_inference is None
        and not view.open_code_runs
        and not view.running_code
        and not view.is_told_of_code()
    )


async def wait_for_parked(state: HostServerState, *, context_id: str) -> ContextView:
    """Wait until the Context's latest inference ended, keeping it open."""

    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=parked,
        what="the Context to park",
    )
