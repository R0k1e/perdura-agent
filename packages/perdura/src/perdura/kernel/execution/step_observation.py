"""What one Step observed, as the one digest the no-progress rule compares.

For a completed Step the observation is what came back to the Agent from its
call: the outcome, the whole printed text by content, the results of the
Step's own shows, the requests it issued (operation name and arguments, in
issue order), and the executed code by its parsed syntax tree, so whitespace
and comments do not matter. A different question or a different attempt is a
new observation even when its answer is the same. Output is compared as
written; nothing is normalised.

For a Step that ended in a failure the observation is the attempt only: the
outcome, the failure as `failure_signature` states it (category, location and
the kind of the raise, never its message), the requests and the code. What a
failed Step printed or showed before it failed is not part of it, because a
value that changes on every attempt, such as a timestamp, would make the same
failure new each time.

`agent_sentence` is never part of it, so a value a producer states only to the
Agent never makes an observation new.
"""

from __future__ import annotations

import ast
import json
from hashlib import sha256

from perdura.abi.execution.show_operations import SHOW_OPERATIONS
from perdura.abi.execution.syscall import OperationRecord
from perdura.kernel.execution.failure_signature import failure_signature
from perdura.kernel.execution.models import StepTerminal


def step_observation_digest(
    terminal: StepTerminal,
    *,
    printed_sha256: str,
    operations: tuple[OperationRecord, ...],
    code: str | None,
) -> str:
    """Digest one Step's observation.

    `printed_sha256` is the content digest of everything the Step printed; a
    failed Step's is not read. `operations` are the Operations the Step
    issued: their requests are part of what it observed, and for a completed
    Step so are the results of its shows. `code` is the executed code, or for
    a failed Step that ran none, the text its decision returned in its place.
    """

    error = terminal.error
    requests = [
        {
            "name": str(operation.request.name),
            "arguments": operation.request.arguments,
        }
        for operation in operations
    ]
    code_digest = None if code is None else code_observation_digest(code)
    if error is not None:
        signature = failure_signature(error)
        observation: dict[str, object] = {
            "kind": terminal.kind.value,
            "failure": [signature.category, signature.location, signature.kind],
            "requests": requests,
            "code": code_digest,
        }
    else:
        observation = {
            "kind": terminal.kind.value,
            "failure": None,
            "printed": printed_sha256,
            "shows": [
                {
                    "name": str(operation.request.name),
                    "arguments": operation.request.arguments,
                    "outcome": None
                    if operation.outcome is None
                    else operation.outcome.value,
                    "result": None
                    if operation.result is None
                    else operation.result.model_dump(mode="json"),
                }
                for operation in operations
                if str(operation.request.name) in SHOW_OPERATIONS
            ],
            "requests": requests,
            "code": code_digest,
        }
    canonical = json.dumps(observation, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def code_observation_digest(code: str) -> str:
    """The code by its syntax tree without positions; unparsable code by its text."""

    try:
        normalised = ast.dump(ast.parse(code), include_attributes=False)
    except (SyntaxError, ValueError):
        normalised = code
    return sha256(normalised.encode("utf-8")).hexdigest()


__all__ = ["code_observation_digest", "step_observation_digest"]
