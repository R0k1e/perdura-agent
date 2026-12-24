"""Keep concurrent Context fixture turns on their actual goal scripts."""

from collections import deque
from collections.abc import Sequence

from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    instructed_with,
)


class GoalRoutedInferenceServer(QueuedInferenceServer):
    def __init__(self, initial_responses: Sequence[ScriptedTurn] = ()) -> None:
        super().__init__(initial_responses)
        self._turns: dict[str, deque[ScriptedTurn]] = {}

    def enqueue_for(self, goal: str, turn: ScriptedTurn) -> None:
        self._turns.setdefault(goal, deque()).append(turn)

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        marked = self._marked_answer(request.payload)
        if marked is not None:
            return marked
        for goal, turns in self._turns.items():
            if instructed_with(request.payload, goal):
                return turns.popleft() if turns else None
        return None
