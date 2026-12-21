"""Pure native Run residency and start-time activation projections."""

from collections.abc import Iterable

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationRecord
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunLimit,
    CodeRunRecord,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import SANDBOX_ORDER, CurrentFilePolicy
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.execution.directives import RunActivation, RunRebindAuthority
from perdura.kernel.execution.media_retention import referenced_media_digests
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    retained_generation_references,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import OperationId, RunId, SubscriptionId

# ``never`` refuses what ``on-request`` may ask for.
_APPROVAL_ORDER = (ApprovalPolicy.NEVER, ApprovalPolicy.ON_REQUEST)


def explicit_run_security(configuration: ResolvedContext) -> RequestFlags:
    """Only authenticated Run flags override the current Instance policy."""

    settings = configuration.settings
    return RequestFlags(
        sandbox=settings.sandbox
        if configuration.setting_origin_for("sandbox").scope is OwnerScopeKind.CONTEXT
        else None,
        approval=settings.approval
        if configuration.setting_origin_for("approval").scope is OwnerScopeKind.CONTEXT
        else None,
    )


def run_flags(run: RunRecord) -> RequestFlags:
    """The flags a Run was admitted under.

    The narrowest when their only record is lost: work that goes on from the
    Run never gets more than its request had.
    """

    if run.request_flags is not None:
        return run.request_flags
    if isinstance(run.configuration, UnreadRunConfiguration) and run.configuration.lost:
        return RequestFlags(sandbox=SANDBOX_ORDER[0], approval=_APPROVAL_ORDER[0])
    return explicit_run_security(run.configuration)


def admitted_request_flags(state: ContextState, run_id: RunId) -> RequestFlags:
    """Resolve native request authority, with an explicit old-record fallback."""

    admission = state.code_runs.admission_for_legacy_run(run_id)
    return (
        run_flags(state.run(run_id)) if admission is None else admission.request_flags
    )


def narrowest_flags(
    candidates: Iterable[RequestFlags], *, instance: RequestFlags
) -> RequestFlags:
    """Each field as its narrowest candidate has it.

    A candidate that leaves a field to the Instance counts with the Instance's
    current value, and the field stays unstated when such a one is narrowest.
    """

    flags = tuple(candidates)
    sandboxes = [item.sandbox or instance.sandbox for item in flags]
    approvals = [item.approval or instance.approval for item in flags]
    sandbox = min(filter(None, sandboxes), key=SANDBOX_ORDER.index, default=None)
    approval = min(filter(None, approvals), key=_APPROVAL_ORDER.index, default=None)
    return RequestFlags(
        sandbox=None
        if any(
            item.sandbox is None and value is sandbox
            for item, value in zip(flags, sandboxes, strict=True)
        )
        else sandbox,
        approval=None
        if any(
            item.approval is None and value is approval
            for item, value in zip(flags, approvals, strict=True)
        )
        else approval,
    )


def requesting_run(
    state: ContextState,
    run_id: RunId | None,
    subscription_id: SubscriptionId | None,
) -> RunId | None:
    """The Run whose request code works for: its submitter, or its subscriber."""

    if run_id is not None or subscription_id is None:
        return run_id
    return next(
        (
            item.subscription.registered_by_run_id
            for item in state.events.subscriptions
            if item.subscription.subscription_id == subscription_id
        ),
        None,
    )


def subscription_flags(
    state: ContextState, subscription_id: SubscriptionId
) -> RequestFlags | None:
    """The flags a subscription recorded when it was registered, if it did."""

    record = state.events.get(subscription_id)
    return None if record is None else record.subscription.request_flags


def work_flags(
    state: ContextState,
    run_id: RunId | None,
    subscription_id: SubscriptionId | None,
    *,
    inference_id: OperationId | None = None,
) -> RequestFlags:
    """The flags of the request code works for: its submitter's, or those its
    subscription recorded; the Instance's when it names neither."""

    if inference_id is not None:
        admission = state.code_runs.inference_admission(inference_id)
        if admission is not None:
            return admission.request_flags
        if run_id is None:
            raise ValueError("CodeRun's originating Inference is absent")
    if run_id is None and subscription_id is not None:
        recorded = subscription_flags(state, subscription_id)
        if recorded is not None:
            return recorded
    requested = requesting_run(state, run_id, subscription_id)
    return (
        RequestFlags()
        if requested is None
        else admitted_request_flags(state, requested)
    )


def submitting_request(
    state: ContextState, submission: CodeRunSubmission
) -> RunId | None:
    """The retained Run whose flags may need their historical configuration."""

    origin = submission.inference_origin
    if (
        origin is not None
        and state.code_runs.inference_admission(origin.operation_id) is not None
    ):
        return None
    return requesting_run(
        state, None if origin is None else origin.run_id, submission.subscription_id
    )


def code_run_security(
    state: ContextState, submission: CodeRunSubmission
) -> RequestFlags:
    """The flags this code runs under: its request's, or those it was limited to."""

    record = state.code_runs.record(submission.code_run_id)
    if record is not None and record.limit is not None:
        return record.limit.flags
    origin = submission.inference_origin
    return work_flags(
        state,
        None if origin is None else origin.run_id,
        submission.subscription_id,
        inference_id=None if origin is None else origin.operation_id,
    )


def submitted_now_security(
    state: ContextState, flags: RequestFlags, *, instance: RequestFlags
) -> RequestFlags:
    """The flags code submitted now would run under beside current code."""

    limit = limit_beside_running_code(state, flags, instance=instance)
    return flags if limit is None else limit.flags


def code_call_security(state: ContextState, operation: OperationRecord) -> RequestFlags:
    """The flags a call of code was made under, also after that code ended."""

    record = _calling_record(state, _code_origin(operation))
    if record.limit is not None:
        return record.limit.flags
    admission = state.code_runs.admitted_inference_for_code_run(record.code_run_id)
    return (
        admission.request_flags
        if admission is not None
        else work_flags(state, record.run_id, record.subscription_id)
    )


def calling_request(state: ContextState, operation: OperationRecord) -> RunId | None:
    """The Run whose request a call of code works for, also after it ended."""

    record = _calling_record(state, _code_origin(operation))
    if state.code_runs.admitted_inference_for_code_run(record.code_run_id) is not None:
        return None
    return requesting_run(state, record.run_id, record.subscription_id)


def _code_origin(operation: OperationRecord) -> CodeRunOperationOrigin:
    origin = operation.origin
    if not isinstance(origin, CodeRunOperationOrigin):
        raise ValueError("Only a call of code has the flags of its CodeRun")
    return origin


def narrower_sandbox(
    left: RequestFlags, right: RequestFlags, *, instance: RequestFlags
) -> bool:
    """Whether the left flags allow a smaller sandbox than the right ones now."""

    first, second = (item.sandbox or instance.sandbox for item in (left, right))
    return (
        first is not None
        and second is not None
        and SANDBOX_ORDER.index(first) < SANDBOX_ORDER.index(second)
    )


def flags_for_a_child(
    flags: RequestFlags, *, instance: RequestFlags
) -> RequestFlags | None:
    """What work under these flags lets a child Agent do, None when all it may.

    A child has its parent's permissions, so only a narrower flag is stated.
    """

    narrowed = narrowest_flags((flags, RequestFlags()), instance=instance)
    return narrowed if narrowed.stated else None


def limit_beside_running_code(
    state: ContextState, flags: RequestFlags, *, instance: RequestFlags
) -> CodeRunLimit | None:
    """What narrower code that runs now takes from code submitted beside it.

    One process runs all of a Context's code, so code with wider flags starts
    at once under the narrower ones instead of waiting for that code to end.
    """

    limit: CodeRunLimit | None = None
    for claim in state.code_runs.running:
        held = _running_flags(state, claim)
        approval = flags.approval or instance.approval
        other_approval = held.approval or instance.approval
        update: dict[str, SandboxMode | ApprovalPolicy] = {}
        if narrower_sandbox(held, flags, instance=instance) and (
            sandbox := held.sandbox or instance.sandbox
        ):
            update["sandbox"] = sandbox
        if (
            approval is not None
            and other_approval is not None
            and _APPROVAL_ORDER.index(other_approval) < _APPROVAL_ORDER.index(approval)
        ):
            update["approval"] = other_approval
        if update:
            flags = flags.model_copy(update=update)
            limit = CodeRunLimit(flags=flags, beside=claim.code_run_id)
    return limit


def _running_flags(state: ContextState, claim: CodeRunClaim) -> RequestFlags:
    submission = state.code_runs.submission(claim.code_run_id)
    return (
        RequestFlags() if submission is None else code_run_security(state, submission)
    )


def _calling_record(
    state: ContextState, origin: CodeRunOperationOrigin
) -> CodeRunRecord:
    return next(
        item
        for item in reversed(state.code_runs.records)
        if item.claim_id == origin.claim_message_id
    )


def call_limit_sentence(state: ContextState, operation: OperationRecord) -> str | None:
    """Why this call may do less than its request, None when it may not."""

    origin = operation.origin
    if not isinstance(origin, CodeRunOperationOrigin):
        return None
    return limit_sentence(state, _calling_record(state, origin).code_run_id)


def limit_sentence(state: ContextState, code_run_id: CodeRunId) -> str | None:
    """Why this code may do less than its request, None when it may not."""

    record = state.code_runs.record(code_run_id)
    if record is None or record.limit is None:
        return None
    beside = state.code_runs.record(record.limit.beside)
    title = "" if beside is None or beside.title is None else f" ({beside.title!r})"
    return (
        f"CodeRun {record.limit.beside}{title} has narrower permissions and was "
        "running when this code started, so this code has them too. Code submitted "
        "after that CodeRun has ended is not limited by it."
    )


def instance_flags(policy: CurrentFilePolicy) -> RequestFlags:
    """The Instance's own sandbox and approval, as this policy states them."""

    return RequestFlags(
        sandbox=policy.lineage.sandbox, approval=policy.lineage.approval
    )


def with_run_security(
    policy: CurrentFilePolicy, flags: RequestFlags
) -> CurrentFilePolicy:
    """This current policy under the flags one request stated for its execution."""

    if not flags.stated:
        return policy
    return policy.model_copy(
        update={"lineage": policy.lineage.model_copy(update=flags.model_dump())}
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
