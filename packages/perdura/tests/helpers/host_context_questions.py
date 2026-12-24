"""Wait on a running Host for what the rows of one Context answer."""

from collections.abc import Callable

import anyio
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId

from helpers.host_state import HostServerState
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

# A commit wakes the waiter. What another Context still has to finish does not.
_RECHECK_SECONDS = 0.25


async def wait_for_answer[AnswerT](
    state: HostServerState,
    *,
    context_id: str,
    question: Callable[[ContextRows], AnswerT | None],
    what: str,
) -> AnswerT:
    """Ask after every commit until the question has an answer."""

    runtime = state.services.runtime
    context = ContextId(context_id)
    # A Host that has just started may not have opened the Context yet.
    await runtime.current(context)
    subscription = runtime.subscribe(context)
    try:
        deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while True:
            answer = await runtime.read(context, question)
            if answer is not None:
                return answer
            remaining = deadline - anyio.current_time()
            if remaining <= 0:
                raise AssertionError(
                    f"Context never reached {what} within "
                    f"{RUNTIME_OBSERVATION_BUDGET_SECONDS}s; "
                    f"{await runtime.read(context, describe_context)}"
                )
            # product-budget: a recheck interval within the shared backstop above
            with anyio.move_on_after(min(_RECHECK_SECONDS, remaining)):
                await subscription.receive()
    finally:
        await subscription.aclose()


def describe_context(rows: RowReader) -> str:
    inferences = ", ".join(
        f"{item.origin.operation_id}="
        f"{'active' if item.lifecycle is None else item.lifecycle.phase.value}"
        for item in rows.all(INFERENCE)
    )
    code = ", ".join(
        str(item.code_run_id) for item in rows.where(CODE_RUN_RECORD, "live", "1")
    )
    return f"inferences=[{inferences}] unsettled code=[{code}]"


def settled_inferences(rows: RowReader, count: int) -> tuple[str, ...] | None:
    """The ids of all Inferences once there are `count` and none is active."""

    if rows.where(INFERENCE, "live", "1"):
        return None
    ended = tuple(str(item.origin.operation_id) for item in rows.all(INFERENCE))
    return ended if len(ended) == count else None


__all__ = ["describe_context", "settled_inferences", "wait_for_answer"]
