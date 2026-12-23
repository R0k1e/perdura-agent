"""Rebind a retired Run's frozen inputs to the Context's current owner."""

from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunRebindAuthority
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.runtime_projection import (
    explicit_run_security,
    with_run_security,
)


def run_rebind_authority(
    state: ContextState,
    run: RunRecord,
    *,
    file_policy: CurrentFilePolicy,
) -> RunRebindAuthority:
    """Prove the current exact owner before projecting frozen ordinary inputs."""
    if run.invocation.context_id != state.record.context_id:
        raise ValueError("Runtime Run belongs to another Context")
    if run_by_id(state, run.invocation.run_id) != run:
        raise ValueError("Runtime binding requires the current canonical Run record")
    if run.attempt is None:
        raise ValueError("Runtime binding requires an actual Run attempt")
    if file_policy.lineage.nodes[-1] != state.record:
        raise ValueError("Runtime File permissions require the current exact leaf")
    require_open_lineage(file_policy.lineage.nodes)
    # Explicit operator flags stay frozen; Instance policy and grants stay live.
    file_policy = with_run_security(
        file_policy, explicit_run_security(run.configuration)
    )
    return RunRebindAuthority(
        run=run,
        attempt=run.attempt,
        settings=run.configuration.settings,
        sandbox=file_policy.lineage.sandbox,
        file_policy=file_policy,
    )


__all__ = ["run_rebind_authority"]
