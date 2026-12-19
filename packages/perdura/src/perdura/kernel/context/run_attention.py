"""The one derivation of the finally failed Run a person is shown.

The Dashboard and workspace reclaim ask this function instead of reading a
Run phase themselves.
"""

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.models import RunRecord


def run_needing_attention(state: ContextState) -> RunRecord | None:
    """The latest Run when it finally failed in a Context still open to work.

    Nothing replaces such a Run by itself, so the person is shown it. A
    closed Context's last failure is the person's or an ancestor's own doing.
    """

    latest = state.runs[-1] if state.runs else None
    if (
        latest is None
        or not run_finally_failed(latest)
        or state.record.lifecycle is ContextLifecycle.CLOSED
    ):
        return None
    return latest


__all__ = ["run_needing_attention"]
