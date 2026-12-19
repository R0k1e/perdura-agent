"""A conversation Run is offered to its naming inference at most once.

A Run admitted before the process started, a Run a caller named, and a Run
already attempted are not offered again; a failed inference records nothing.
"""

from __future__ import annotations

from collections.abc import Sequence

import anyio
import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
from perdura.abi.plugin.provider_usage import ProviderErrorCategory, ProviderErrorCode
from perdura.app.run_naming import RunNaming
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, OccurredAt
from returns.result import Failure, Result

pytestmark = pytest.mark.anyio


class _Contexts:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        del context_id
        return self.state


class _Inference:
    def __init__(self) -> None:
        self.runs: list[RunRecord] = []

    async def complete(
        self,
        run: RunRecord,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, deadline
        self.runs.append(run)
        return Failure(
            ProviderError(
                category=ProviderErrorCategory.TRANSPORT,
                code=ProviderErrorCode.TIMEOUT,
                summary="no answer",
                location="test.naming",
            )
        )


class _Commands:
    def __init__(self) -> None:
        self.submitted = 0

    async def submit(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        self.submitted += 1


def _conversation_state(*, admitted_at: float) -> ContextState:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    trigger = state.communication.messages[0]
    (run,) = state.runs
    conversation = run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={
                    "communication_origin": RunCommunicationOrigin(
                        source_context_id=state.record.context_id,
                        channel_id=trigger.channel_id,
                        message_id=trigger.message_id,
                    ),
                }
            ),
            "admitted_at": OccurredAt(admitted_at),
        }
    )
    return state.model_copy(update={"runs": (conversation,)})


def _naming(
    state: ContextState, inference: _Inference, commands: _Commands
) -> RunNaming:
    return RunNaming(
        contexts=_Contexts(state),  # type: ignore[arg-type]
        directory=ContextDirectory,
        commands=commands,  # type: ignore[arg-type]
        coordinator=None,  # type: ignore[arg-type]
        inference=inference,
        clock=lambda: OccurredAt(200.0),
        deadline=LocalDeadline.idle_only,
        started_at=OccurredAt(100.0),
    )


async def test_a_failed_naming_is_attempted_once_and_records_nothing() -> None:
    state = _conversation_state(admitted_at=150.0)
    inference, commands = _Inference(), _Commands()
    naming = _naming(state, inference, commands)

    async with anyio.create_task_group() as task_group:
        await naming.name_new_runs(state.record.context_id, task_group)
    async with anyio.create_task_group() as task_group:
        await naming.name_new_runs(state.record.context_id, task_group)

    assert [run.invocation.run_id for run in inference.runs] == [
        state.runs[0].invocation.run_id
    ]
    assert commands.submitted == 0


async def test_a_run_admitted_before_the_process_started_is_not_named() -> None:
    state = _conversation_state(admitted_at=50.0)
    inference, commands = _Inference(), _Commands()

    async with anyio.create_task_group() as task_group:
        await _naming(state, inference, commands).name_new_runs(
            state.record.context_id, task_group
        )

    assert inference.runs == []
