"""The one narrowing from a visibility context to committed Job state.

`MessageVisibilityContext.committed_state` is typed as the frozen-model
supertype in `perdura-abi`, which must not import the Runtime distribution's
`ContextState`. Every kernel predicate narrows it here rather than each
writing its own check, so "read-only over already-committed state" has one
enforcement point.
"""

from __future__ import annotations

from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.kernel.context.state import ContextState


def context_visibility_state(
    context: MessageVisibilityContext,
    *,
    location: str,
) -> ContextState:
    """Return the committed Job state one visibility predicate may read."""

    state = context.committed_state
    if not isinstance(state, ContextState):
        raise ValueError(
            f"{location}: a visibility predicate requires committed ContextState; "
            f"actual_type={type(state).__qualname__!r} task_id={context.context_id!r}"
        )
    return state


__all__ = ["context_visibility_state"]
