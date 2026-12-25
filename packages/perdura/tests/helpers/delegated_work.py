"""A scripted model that settles the WorkItem a delegation gave it.

The receiver of a delegation learns its WorkItem id from its own request, so a
fixed script cannot name it. This server reads the id the way a model does.
"""

import json
import re
from collections.abc import Mapping

from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    input_text,
)
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_WORK_ITEM_ID = re.compile(r"w_[0-9a-z]{12}")
# The input of an Agent's first inference, as the JSON-quoted prompt shows it.
_OPENING_INPUT = re.compile(
    r'\[Input\]\\n\{\\"opening\\": \{\\"message_id\\": \\"(m_[0-9a-z]+)\\"'
)


class DelegatedWorkInference(QueuedInferenceServer):
    """Answers the first request whose input holds a task marker with its program.

    In the program ``item`` is the WorkItem that request newly shows. The
    delegating code joins a marker from two literals, so its result shows none.

    ``openings`` answer the opening request of an Agent whose instructions show
    the marker; in the program ``opening`` is the id that request's input names.
    """

    def __init__(
        self,
        *responses: ScriptedTurn,
        tasks: Mapping[str, str],
        openings: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(responses)
        self._tasks = dict(tasks)
        self._openings = dict(openings or {})
        self._settled: set[str] = set()

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only a repr-quoted WorkItem id is put in front of a program the test fixed.",
    )
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = json.dumps(request.payload)
        opening = _OPENING_INPUT.search(text)
        for marker, program in tuple(self._openings.items()):
            if opening is not None and marker in text:
                del self._openings[marker]
                return execute_python_turn(
                    "Look at the opening.",
                    f"opening = {opening.group(1)!r}\n{program}",
                )
        # A delegator's prompt lists the tasks it handed over: only the receiver
        # is asked to answer one.
        asked = input_text(request.payload)
        for marker, program in tuple(self._tasks.items()):
            if marker in asked:
                del self._tasks[marker]
                (item,) = set(_WORK_ITEM_ID.findall(text)) - self._settled
                self._settled.add(item)
                return execute_python_turn(
                    "Finish the task.", f"item = me.get({item!r})\n{program}"
                )
        return super()._answer_outside_the_script(request)


__all__ = ["DelegatedWorkInference"]
