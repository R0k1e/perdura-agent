"""Script native communication requests without spending a turn on other wakes."""

from perdura.api.http.deps import HostServerState
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState

from helpers.host_context_observation import wait_for_context_state
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
)


class NativeCommunicationInference(QueuedInferenceServer):
    def __init__(self) -> None:
        super().__init__(())

    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        selected = super()._answer_outside_the_script(request)
        return selected if selected is not None else "The communication is recorded."


async def wait_for_communication_code(
    host: HostServerState, context_id: str, count: int
) -> ContextState:
    state = await wait_for_context_state(
        host,
        context_id=context_id,
        predicate=lambda current: len(current.code_runs.settled) >= count,
        what=f"{count} communication CodeRuns to settle",
    )
    for settled in state.code_runs.settled:
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
    return state


async def wait_for_delivery_inputs(
    host: HostServerState,
    context_id: str,
    inference: NativeCommunicationInference,
    count: int = 1,
) -> list[dict[str, object]]:
    """Read the actual native model inputs, using the delivery member parser."""
    # The native path is checked after the delivery member joins the trial.
    from helpers.delivery_notice_inference import delivery_inputs  # noqa: PLC0415

    await wait_for_context_state(
        host,
        context_id=context_id,
        predicate=lambda _: len(delivery_inputs(inference.received_payloads)) >= count,
        what=f"{count} native delivery outcomes to reach the model",
    )
    return delivery_inputs(inference.received_payloads)
