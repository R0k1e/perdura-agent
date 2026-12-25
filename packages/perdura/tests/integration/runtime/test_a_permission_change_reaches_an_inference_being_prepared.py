"""A permission changed while an inference is prepared does not fail it.

The person's change commits after the Host dispatched the inference and before
it reads what the Agent may do. The test holds the Host at that point, so the
order does not depend on how fast either one runs.
"""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.kernel.context.code_run_state import InferenceExecution, InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_an_inference_reads_the_permissions_changed_while_it_was_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = ContextInferenceFacts.__call__
    declared: list[bool] = []

    async with scripted_inference(tmp_path, monkeypatch, ("Hello.",)):
        async with open_lane_host(tmp_path) as host:

            async def change_then_gather(
                self: ContextInferenceFacts,
                state: ContextState,
                inference: InferenceExecution,
                input_message_id: MessageId,
                *,
                anchor: MessageId | None,
                maintenance: bool,
                now: OccurredAt,
            ) -> InferenceFacts:
                if not declared:
                    await permitted_personal_context(host)
                    current = await view_context(
                        self.runtime.contexts, state.record.context_id
                    )
                    declared.append(
                        current.record.declarations != state.record.declarations
                    )
                return await gather(
                    self,
                    state,
                    inference,
                    input_message_id,
                    anchor=anchor,
                    maintenance=maintenance,
                    now=now,
                )

            monkeypatch.setattr(ContextInferenceFacts, "__call__", change_then_gather)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Hello")
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    admission.lifecycle is not None
                    and admission.lifecycle.settled_at is not None
                    for admission in state.inferences
                ),
                what="the inference to end",
            )
    assert declared == [True]
    (admission,) = ended.inferences
    assert admission.lifecycle is not None
    assert admission.lifecycle.phase is InferencePhase.SUCCEEDED, admission.lifecycle
