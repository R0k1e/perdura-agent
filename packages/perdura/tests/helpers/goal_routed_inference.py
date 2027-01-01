"""Keep concurrent Context fixture turns on their actual goal scripts."""

from collections import deque
from collections.abc import Sequence

from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    input_text,
    instructed_with,
)

# An input that is the opening, in the JSON-escaped text a request asks with.
_OPENING = r"{\"opening\": {\"message_id\""


class GoalRoutedInferenceServer(QueuedInferenceServer):
    def __init__(self, initial_responses: Sequence[ScriptedTurn] = ()) -> None:
        super().__init__(initial_responses)
        self._turns: dict[str, deque[ScriptedTurn]] = {}
        self._openings: dict[str, ScriptedTurn] = {}

    def enqueue_for(self, goal: str, turn: ScriptedTurn) -> None:
        self._turns.setdefault(goal, deque()).append(turn)

    def answer_opening(self, goal: str, turn: ScriptedTurn) -> None:
        """Answer the opening of the Agent with this goal, if it is asked.

        What the Agent is given takes the place of its opening when it arrives
        before the first prompt is built, so a script cannot count on either.
        """

        self._openings[goal] = turn

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        marked = self._marked_answer(request.payload)
        if marked is not None:
            return marked
        if _OPENING in input_text(request.payload):
            for goal, turn in self._openings.items():
                if instructed_with(request.payload, goal):
                    return turn
        for goal, turns in self._turns.items():
            if instructed_with(request.payload, goal):
                return turns.popleft() if turns else None
        return None
