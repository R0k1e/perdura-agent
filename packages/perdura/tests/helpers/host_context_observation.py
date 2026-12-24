"""Bounded observation of actual native Context state from body-free log advances."""

from __future__ import annotations

from collections.abc import Callable

import anyio
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.app.application_services import ApplicationServices
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, RunId

from helpers.http_app import on_host_loop
from helpers.queued_inference import NATIVE_REPORT_RETURN_MARKER
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

# A log advance wakes the waiter at once, but a predicate that also reads the
# scripted provider can become true without one. A predicate found true by a
# recheck counts only once the Host is quiet, so the waiter never returns ahead
# of work another Context still has to finish.
_RECHECK_SECONDS = 0.25


def _host_is_quiet(services: ApplicationServices) -> bool:
    """No Context holds a queued or running inference or CodeRun."""

    for entry in services.runtime.state.contexts.entries:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        try:
            code_runs = services.runtime.resident_state(
                entry.intent.context_id
            ).code_runs
        except ContextRuntimeUnavailableError:
            continue
        if code_runs.active_inference() or code_runs.pending or code_runs.running:
            return False
    return True


def describe_context_progress(snapshot: ContextState) -> str:
    """The Inferences and the current Operations.

    Current state holds every unsettled Operation, so the description reads the
    same whether or not the Context loaded its history.
    """

    inferences = ", ".join(
        f"{fact.inference_id}={fact.phase.value}(error={fact.error})"
        for fact in inference_read_facts(snapshot)
    )
    operations = ", ".join(
        f"{item.operation_id}={item.phase.value}"
        for item in snapshot.current_operations.operations
    )
    return f"context={snapshot.record.context_id} inferences=[{inferences}] operations=[{operations}]"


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
    predicate: Callable[[ContextState], bool],
    what: str,
) -> ContextState:
    """Wait until the Context's state satisfies `predicate`.

    The whole wait, `predicate` included, runs on the loop of the Host.
    """

    return await on_host_loop(
        state.services,
        lambda: _observe_context_state(
            state.services,
            context=ContextId(context_id),
            predicate=predicate,
            what=what,
        ),
    )


async def _observe_context_state(
    services: ApplicationServices,
    *,
    context: ContextId,
    predicate: Callable[[ContextState], bool],
    what: str,
) -> ContextState:
    runtime = services.runtime
    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    # A Host that has just started may not have opened the Context yet.
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS) as opening:
        await runtime.current(context)
    if opening.cancelled_caught:
        raise AssertionError(
            f"Context {context} did not open within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s"
        )
    subscription = runtime.subscribe(context)
    try:
        advanced = True
        while True:
            snapshot = runtime.resident_state(context)
            if predicate(snapshot) and (advanced or _host_is_quiet(services)):
                return snapshot
            remaining = deadline - anyio.current_time()
            if remaining <= 0:
                break
            advanced = False
            # product-budget: a recheck interval within the shared backstop
            with anyio.move_on_after(max(0.0, min(_RECHECK_SECONDS, remaining))):
                await subscription.receive()
                advanced = True
        observed = runtime.resident_state(context)
        if predicate(observed):
            return observed
        raise AssertionError(
            f"Context never reached {what} within {RUNTIME_OBSERVATION_BUDGET_SECONDS}s; {describe_context_progress(observed)}"
        )
    finally:
        await subscription.aclose()


async def wait_for_run_phase(
    state: HostServerState, *, context_id: str, run_id: str, phase: RunPhase
) -> None:
    run = RunId(run_id)

    def observed_phase(snapshot: ContextState) -> RunPhase | None:
        return next(
            (
                fact.phase
                for fact in inference_read_facts(snapshot)
                if fact.inference_id == run
            ),
            None,
        )

    snapshot = await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda current: observed_phase(current) is phase
        or observed_phase(current) in SETTLED_RUN_PHASES,
        what=f"Inference {run_id} phase {phase.value}",
    )
    if observed_phase(snapshot) is not phase:
        raise AssertionError(
            f"Inference settled before reaching {phase.value}; {describe_context_progress(snapshot)}"
        )


# A Context a test keeps using parks: its code ends, and the scripted model
# answers that CodeRun's settlement with a reply that calls no tool, so the
# inference ends and the Context stays open with nothing running.
PARK_PROGRAM = f"None  # {NATIVE_REPORT_RETURN_MARKER}"


def parked(snapshot: ContextState) -> bool:
    """Whether an inference ended and nothing runs or waits to run since."""

    return (
        any(item.lifecycle is not None for item in snapshot.code_runs.admissions)
        and snapshot.code_runs.active_inference() is None
        and not snapshot.code_runs.pending
        and not snapshot.code_runs.running
    )


def latest_inference_phase(snapshot: ContextState) -> RunPhase | None:
    """The phase of the Context's latest inference, or None before the first."""

    facts = inference_read_facts(snapshot)
    return facts[-1].phase if facts else None


async def wait_for_parked(state: HostServerState, *, context_id: str) -> ContextState:
    """Wait until the Context's latest inference ended, keeping it open."""

    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=parked,
        what="the Context to park",
    )
