"""Build an Agent's first prompt only once it was given something.

A busy machine reaches this order by itself: an opening is admitted before what
made the Agent hands anything to it. A test that counts model calls fixes it.
"""

import pytest
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.primitive.identities import ContextId

from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost


def prompts_wait_for_messages(
    host: LaneHost,
    monkeypatch: pytest.MonkeyPatch,
    *,
    messages: int = 1,
    except_in: str | None = None,
) -> None:
    server = host_server_state(host.app)
    gather = ContextInferenceFacts.__call__

    async def gather_after_the_messages(
        self: ContextInferenceFacts, context_id: ContextId, *args, **kwargs
    ) -> InferenceFacts:
        if str(context_id) != except_in:
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: (
                    sum(entry.channel_id is not None for entry in state.inputs)
                    >= messages
                ),
                what="what the Agent is given",
            )
        return await gather(self, context_id, *args, **kwargs)

    monkeypatch.setattr(ContextInferenceFacts, "__call__", gather_after_the_messages)


__all__ = ["prompts_wait_for_messages"]
