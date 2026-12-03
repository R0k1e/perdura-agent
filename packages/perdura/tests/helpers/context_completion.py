"""Join Context work across independently bounded public observation requests.

One waiting observation ends at the Host's own result wait window, which a busy
machine can outlast. A Host timeout leaves the goal pending, so these helpers
observe again until the goal settles, bounded only by the shared backstop.
"""

import anyio
from perdura.sdk import Client, ContextCompletionReport, ContextGoalResult, ContextId
from perdura.sdk.errors import RemoteFailure, RemoteProblem, RemoteProblemKind
from returns.result import Failure, Result

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


def _host_wait_ended(observed: Result[object, RemoteFailure]) -> bool:
    if not isinstance(observed, Failure):
        return False
    error = observed.failure()
    return isinstance(error, RemoteProblem) and error.code is RemoteProblemKind.TIMEOUT


async def observe_context_completion(
    client: Client, context_id: ContextId
) -> Result[ContextCompletionReport, RemoteFailure]:
    """Observe until the goal settles, with no bound of its own.

    For a caller that bounds the wait itself, such as by whether any Context of
    a group it started is still advancing.
    """
    while True:
        observed = await client.contexts.completion(context_id, wait_for_result=True)
        if not _host_wait_ended(observed):
            return observed


async def wait_for_context_completion(
    client: Client, context_id: ContextId
) -> Result[ContextCompletionReport, RemoteFailure]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        return await observe_context_completion(client, context_id)


async def wait_for_context_result(
    client: Client, context_id: ContextId
) -> Result[ContextGoalResult, RemoteFailure]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            observed = await client.contexts.result(context_id, wait_for_result=True)
            if not _host_wait_ended(observed):
                return observed
