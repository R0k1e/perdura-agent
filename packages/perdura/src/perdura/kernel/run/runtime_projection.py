"""Pure native Run residency and start-time activation projections."""

from typing import TypedDict

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationRecord
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.context.code_run_state import CodeRunSubmission
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation, RunRebindAuthority
from perdura.kernel.execution.media_retention import referenced_media_digests
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    retained_generation_references,
)
from perdura.kernel.run.models import RunRecord


class RunSecurityOverrides(TypedDict, total=False):
    sandbox: SandboxMode
    approval: ApprovalPolicy


def explicit_run_security(configuration: ResolvedContext) -> RunSecurityOverrides:
    """Only authenticated Run flags override the current Instance policy."""
    controls: RunSecurityOverrides = {}
    if (
        configuration.setting_origin_for("sandbox").scope is OwnerScopeKind.CONTEXT
        and configuration.settings.sandbox is not None
    ):
        controls["sandbox"] = configuration.settings.sandbox
    if (
        configuration.setting_origin_for("approval").scope is OwnerScopeKind.CONTEXT
        and configuration.settings.approval is not None
    ):
        controls["approval"] = configuration.settings.approval
    return controls


def code_run_security(
    state: ContextState, submission: CodeRunSubmission
) -> RunSecurityOverrides:
    """The flags of the request whose Inference submitted this code.

    Code no request started, as a subscription's, has none.
    """

    origin = submission.inference_origin
    if origin is None:
        return {}
    return explicit_run_security(state.run(origin.run_id).configuration)


def code_call_run(state: ContextState, operation: OperationRecord) -> RunRecord | None:
    """The Run whose code made this call, also after that code ended."""

    origin = operation.origin
    if not isinstance(origin, CodeRunOperationOrigin):
        raise ValueError("Only a call of code has the flags of its CodeRun")
    record = next(
        item
        for item in reversed(state.code_runs.records)
        if item.claim_id == origin.claim_message_id
    )
    return None if record.run_id is None else state.run(record.run_id)


def code_call_security(
    state: ContextState, operation: OperationRecord
) -> RunSecurityOverrides:
    """The flags a call of code was made under, also after that code ended."""

    run = code_call_run(state, operation)
    return {} if run is None else explicit_run_security(run.configuration)


def with_run_security(
    policy: CurrentFilePolicy, controls: RunSecurityOverrides
) -> CurrentFilePolicy:
    """This current policy under the flags one request stated for its execution."""

    if not controls:
        return policy
    return policy.model_copy(
        update={"lineage": policy.lineage.model_copy(update=dict(controls))}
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
    if state.run(run.invocation.run_id) != run:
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


def same_runtime_binding(
    left: RunRebindAuthority,
    right: RunRebindAuthority,
) -> bool:
    """Compare construction authority independently of evolving Step history."""
    return (
        left.run.invocation == right.run.invocation
        and left.run.responsible_endpoint_id == right.run.responsible_endpoint_id
        and left.run.driver == right.run.driver
        and left.run.configuration == right.run.configuration
        and left.run.execution_skills == right.run.execution_skills
        and left.model_copy(update={"run": right.run}) == right
    )


def run_activation(
    state: ContextState,
    authority: RunRebindAuthority,
    *,
    keep: int,
    file_policy: CurrentFilePolicy,
) -> RunActivation:
    """Derive destructive-consumer inputs only from the newest owned state."""
    current = run_rebind_authority(state, authority.run, file_policy=file_policy)
    if current != authority:
        raise ValueError("Run activation requires current canonical binding authority")
    return RunActivation(
        **authority.model_dump(),
        owned_generation_references=retained_generation_references(state, keep),
        recovery_generations=namespace_lineage(state, keep),
        referenced_media_digests=referenced_media_digests(
            state.steps, state.step_prompts
        ),
    )
