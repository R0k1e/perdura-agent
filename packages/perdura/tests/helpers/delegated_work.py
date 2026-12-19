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
)
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_WORK_ITEM_ID = re.compile(r"w_[0-9a-z]{12}")


class DelegatedWorkInference(QueuedInferenceServer):
    """Answers the first request that shows each task marker with its program.

    In the program ``item`` is the WorkItem that request newly shows. A marker
    must reach only the receiver's requests: the delegating code joins it from
    two literals.
    """

    def __init__(self, *responses: ScriptedTurn, tasks: Mapping[str, str]) -> None:
        super().__init__(responses)
        self._tasks = dict(tasks)
        self._settled: set[str] = set()

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only a repr-quoted WorkItem id is put in front of a program the test fixed.",
    )
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = json.dumps(request.payload)
        for marker, program in tuple(self._tasks.items()):
            if marker in text:
                del self._tasks[marker]
                (item,) = set(_WORK_ITEM_ID.findall(text)) - self._settled
                self._settled.add(item)
                return execute_python_turn(
                    "Finish the task.", f"item = me.get({item!r})\n{program}"
                )
        return super()._answer_outside_the_script(request)


__all__ = ["DelegatedWorkInference"]
