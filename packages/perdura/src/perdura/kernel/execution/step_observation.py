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
from hashlib import sha256


def code_observation_digest(code: str) -> str:
    """The code by its syntax tree without positions; unparsable code by its text."""

    try:
        normalised = ast.dump(ast.parse(code), include_attributes=False)
    except (SyntaxError, ValueError):
        normalised = code
    return sha256(normalised.encode("utf-8")).hexdigest()


__all__ = ["code_observation_digest"]
