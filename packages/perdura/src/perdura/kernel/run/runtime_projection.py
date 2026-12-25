"""Pure native Run residency and start-time activation projections."""

from collections.abc import Iterable

from perdura.abi.execution.sandbox_policy import ApprovalPolicy, RequestFlags
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.context.file_permissions import SANDBOX_ORDER, CurrentFilePolicy
from perdura.kernel.context.resolution import ResolvedContext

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
