"""The order in which a new Context's opening and its first Message arrive."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from perdura.api.http.deps import HostServerState
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId


def open_after_the_first_message(
    host: HostServerState,
    monkeypatch: pytest.MonkeyPatch,
    opens_late: Callable[[ContextState], bool],
) -> None:
    """Admit an opening only once a Message waits for the same Context.

    A busy machine reaches this order by itself: the opening's prompt then
    already shows the Message that the inference after it answers.
    """

    dispatch = ContextConversationDispatcher.dispatch_pending_context_conversation

    async def dispatch_after_the_message(
        self: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        state = await host.services.runtime.current(context_id)
        if (
            opens_late(state)
            and not state.code_runs.admissions
            and not any(entry.channel_id is not None for entry in state.inbox.entries)
        ):
            return
        await dispatch(self, context_id)

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        dispatch_after_the_message,
    )
