"""A scripted model that keeps one chosen turn open until the test releases it."""

import threading

from helpers.queued_inference import QueuedInferenceServer, ScriptedTurn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

HELD_TURN = "I will wait for the answer."


class HoldingInference(QueuedInferenceServer):
    """Keeps the inference that receives ``HELD_TURN`` in flight until released."""

    def __init__(self, *responses: ScriptedTurn) -> None:
        super().__init__(responses)
        self.holding = threading.Event()
        self.release = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        turn = super()._select_response()
        if turn == HELD_TURN:
            self.holding.set()
            self.release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return turn


__all__ = ["HELD_TURN", "HoldingInference"]
