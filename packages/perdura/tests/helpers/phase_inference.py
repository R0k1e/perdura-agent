"""A scripted model that answers each Agent by the latest phase its request shows.

An Agent is recognised by a marker its requests carry, such as its role text
or a token in its goal. Its phases are markers the test sends it, such as the
text of a message; a request is answered with the turn of the phase whose
marker occurs last in it, once. Any further request in the same phase, such as
a wake after an approval card, is answered with a bare return, so a wake the
test does not order spends no scripted turn.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    execute_python_turn,
    write_scripted_models,
)

DONE = execute_python_turn("Done.", "return")


class PhaseInferenceServer(QueuedInferenceServer):
    def __init__(self, agents: Mapping[str, Mapping[str, ScriptedTurn]]) -> None:
        super().__init__(())
        self._agents = agents
        self._answered: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        asked = json.dumps(request.payload)
        for agent, phases in self._agents.items():
            if agent not in asked:
                continue
            if not phases:
                return DONE
            at, phase = max((asked.rfind(marker), marker) for marker in phases)
            with self._lock:
                if at < 0 or (agent, phase) in self._answered:
                    return DONE
                self._answered.add((agent, phase))
            return phases[phase]
        return DONE


async def start_phase_models(
    store_root: Path, server: PhaseInferenceServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(store_root, server.port, (ScriptedModel(),))
