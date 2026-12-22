"""Canonical named-provider syscall dispatcher."""

from __future__ import annotations

from collections.abc import Callable

import anyio
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.effect_admission import PreparedEffectAdmission
from perdura.abi.execution.effect_deadline import (
    current_effect_barrier,
    extend_local_deadline,
)
from perdura.abi.execution.file_io import FileIORequest
from perdura.abi.execution.run_owned_operations import RunOwnedOperationContext
from perdura.abi.execution.syscall import SyscallRequest, SyscallResult
from perdura.abi.execution.syscall_budget import (
    SyscallBudget,
    SyscallEnforcement,
    syscall_ceiling,
)
from perdura.abi.execution.verified_route import admitted_scope
from perdura.abi.json import validate_json_value
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    PreparedEffectPort,
)
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    PluginContributionOwner,
    contribution_owner_chain,
    format_contribution_owner,
    format_contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionRequiredError,
)
from perdura.abi.plugin.resource_driver import DeviceCallable
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    bound_secret_arguments,
)
from perdura.abi.plugin.security import (
    SecretMaskedError,
    contains_secret_reference,
)
from perdura.kernel.vfs.policy.syscall_guard import (
    KernelOperationTimeoutError,
    ProviderEntry,
)
from perdura.kernel.vfs.rate_limits import OpLimiter, OpRateLimit


class VFSDispatcher:
    """Route one canonical request to the nearest owner that provides it.

    Every operation belongs to the owner scope that contributed it, so one name
    may be provided once per owner and a request resolves along the Task -> Job
    -> Instance chain.
    """

    def __init__(
        self,
        rate_limit_fn: Callable[[str], OpRateLimit | None] | None = None,
    ) -> None:
        self._providers: dict[PluginContributionOwner, dict[str, DeviceCallable]] = {}
        self._operation_registrations: dict[
            PluginContributionOwner, dict[str, KernelOperationRegistration]
        ] = {}
        self._limiters: dict[PluginContributionOwner, dict[str, OpLimiter]] = {}
        self._rate_limit_fn = rate_limit_fn

    def register_kernel_op(
        self,
        registration: KernelOperationRegistration,
        *,
        owner: PluginContributionOwner,
        rate_limit: OpRateLimit | None = None,
    ) -> None:
        resource_type = registration.name
        self._require_available(resource_type, owner)
        self._providers.setdefault(owner, {})[resource_type] = registration.provider
        self._operation_registrations.setdefault(owner, {})[resource_type] = (
            registration
        )
        self._set_rate_limit(resource_type, rate_limit, owner)

    def register_kernel_ops(
        self,
        ops: tuple[KernelOperationRegistration, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        names = tuple(operation.name for operation in ops)
        duplicates = tuple(
            sorted(name for name in frozenset(names) if names.count(name) > 1)
        )
        if duplicates:
            raise ValueError(
                "VFSDispatcher provider names must be unique within one atomic "
                f"registration; owner={format_contribution_owner(owner)!r} "
                f"duplicates={duplicates!r}"
            )
        for name in names:
            self._require_available(name, owner)
        for operation in ops:
            name = operation.name
            self._providers.setdefault(owner, {})[name] = operation.provider
            self._operation_registrations.setdefault(owner, {})[name] = operation
            self._set_rate_limit(name, None, owner)

    def unregister_kernel_ops(
        self,
        resource_types: tuple[str, ...],
        *,
        owner: PluginContributionOwner,
    ) -> None:
        for resource_type in resource_types:
            self._providers.get(owner, {}).pop(resource_type, None)
            self._operation_registrations.get(owner, {}).pop(resource_type, None)
            self._remove_policy(resource_type, owner)

    def has_provider(
        self,
        resource_type: str,
        *,
        owner: PluginContributionOwner,
    ) -> bool:
        return resource_type in self._providers.get(owner, {})

    def _require_available(self, name: str, owner: PluginContributionOwner) -> None:
        if name.strip() == "":
            raise ValueError("VFSDispatcher provider name must be non-empty")
        if self.has_provider(name, owner=owner):
            raise ValueError(
                "VFSDispatcher provider already registered; "
                f"name={name!r} owner={format_contribution_owner(owner)!r}"
            )

    def _set_rate_limit(
        self,
        name: str,
        rate_limit: OpRateLimit | None,
        owner: PluginContributionOwner,
    ) -> None:
        resolved = rate_limit
        if resolved is None and self._rate_limit_fn is not None:
            resolved = self._rate_limit_fn(name)
        if resolved is not None:
            self._limiters.setdefault(owner, {})[name] = OpLimiter(resolved)

    def _remove_policy(self, name: str, owner: PluginContributionOwner) -> None:
        self._limiters.get(owner, {}).pop(name, None)

    def _resolve_operation(
        self,
        name: str,
        chain: ContributionOwnerChain,
    ) -> tuple[PluginContributionOwner, KernelOperationRegistration]:
        for owner in chain:
            registration = self._operation_registrations.get(owner, {}).get(name)
            if registration is not None:
                return owner, registration
        loaded = sorted(
            format_contribution_owner(owner) for owner in self._operation_registrations
        )
        raise KeyError(
            "VFSDispatcher.dispatch: no owner on the binding chain provides the "
            f"operation; name={name!r} "
            f"chain=[{format_contribution_owner_chain(chain)}] "
            f"loaded_owners={loaded!r}"
        )

    async def dispatch(
        self, request: SyscallRequest, ctx: StepKernelCtx
    ) -> SyscallResult:
        name = str(request.name)
        if name == "file.python_io":
            io_request = FileIORequest.model_validate(request.arguments)
            io_request = io_request.model_copy(
                update={
                    "requested_path": io_request.path,
                    "requested_destination": io_request.destination,
                }
            )
            request = request.model_copy(
                update={"arguments": io_request.model_dump(mode="json")}
            )
        owner, declaration = self._resolve_operation(
            name,
            contribution_owner_chain(context_lineage=ctx.context_lineage),
        )
        if declaration.admission is not None:
            declaration.admission(ctx)
        if declaration.prepare is None:
            raise ValueError(f"Operation has no typed effect preparation: {name}")
        if not isinstance(request.arguments, dict):
            raise TypeError("Kernel effect arguments must be a JSON object")
        resolved: ResolvedSecretArguments | None = None
        if (
            request.tool_name is not None
            and isinstance(ctx, RunOwnedOperationContext)
            and contains_secret_reference(request.arguments)
        ):
            # The request is recorded with its references and has been
            # revalidated. The provider prepares and records it as recorded and
            # reads the filled copy only where it needs the value.
            resolved = await ctx.run_owned_operations.resolve_secret_inputs(
                request.tool_name, request.arguments
            )
        checked_denial = None
        while True:
            try:
                prepared = await declaration.prepare(request.arguments, ctx)
                break
            except PermissionCancelledError:
                raise
            except (PermissionRequiredError, PermissionDeniedError) as pending:
                if isinstance(pending, PermissionDeniedError):
                    if (
                        not pending.requirements
                        or checked_denial == pending.requirements
                    ):
                        raise
                    checked_denial = pending.requirements
                # Preparation has not entered the provider. Wait on the same
                # canonical admission, then prepare the original request from
                # current authority and target evidence. Business effects are
                # never replayed here.
                await ctx.require_permissions(
                    pending.requirements,
                    reason=f"Prepare the authorized effect for {name}",
                    disclosure=pending.disclosure,
                )
        try:
            await ctx.require_permissions(
                prepared.requirements,
                reason="\n".join(
                    dict.fromkeys(
                        (
                            f"Permission required for {name}",
                            *(item.reason for item in prepared.target_evidence),
                        )
                    )
                ),
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                refusal_aliases=prepared.refusal_aliases,
                display=prepared.display,
            )
            entry = ProviderEntry()
            limiter = self._limiters.get(owner, {}).get(name)
            if limiter is not None and AgentSignal.SIGTERM not in ctx.pending_signals:
                await limiter.acquire()
            try:
                await ctx.require_permissions(
                    prepared.requirements,
                    reason=f"Execute the frozen prepared effect for {name}",
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                    refusal_aliases=prepared.refusal_aliases,
                    display=prepared.display,
                )
                with bound_secret_arguments(resolved):
                    return _masked_result(
                        await self._call_masked(
                            request, ctx, declaration, prepared, entry, resolved
                        ),
                        resolved,
                    )
            finally:
                if (
                    limiter is not None
                    and AgentSignal.SIGTERM not in ctx.pending_signals
                ):
                    limiter.release()
        finally:
            prepared.close()

    async def _call_masked(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        declaration: KernelOperationRegistration,
        prepared: PreparedEffectPort,
        entry: ProviderEntry,
        resolved: ResolvedSecretArguments | None,
    ) -> SyscallResult:
        if resolved is None:
            return await self._call_under_timeout(
                request, ctx, declaration, prepared, entry
            )
        try:
            return await self._call_under_timeout(
                request, ctx, declaration, prepared, entry
            )
        except Exception as error:
            raise SecretMaskedError(error, resolved.mask) from None

    async def _call_under_timeout(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        declaration: KernelOperationRegistration,
        prepared: PreparedEffectPort,
        entry: ProviderEntry,
    ) -> SyscallResult:
        """Bound the provider by the smaller of its limit and the Step.

        Its limit is the Agent's `operation_timeout`, else the default its
        class declares; a call's own `timeout=` is an argument its provider
        reads.
        """

        operation = str(request.name)
        entered_at = anyio.current_time()
        budget = SyscallBudget.at(
            _deadline_after_authorization(ctx.deadline),
            declaration.ceiling,
            entered_at,
            setting=ctx.settings.operation_timeout,
        )
        if budget.refused:
            raise KernelOperationTimeoutError(
                operation,
                tool=request.tool_name,
                budget=budget,
                entered=False,
            )
        if declaration.enforcement is SyscallEnforcement.PROVIDER:
            return await self._route(prepared, ctx, entry, operation)
        # `move_on_after`, not `fail_after`: a provider TimeoutError stays its
        # own error. Only this scope's expiry is the ceiling firing.
        with (
            anyio.move_on_after(budget.allowed_seconds) as scope,
            syscall_ceiling(scope, budget, entered_at=entered_at),
        ):
            return await self._route(prepared, ctx, entry, operation)
        raise KernelOperationTimeoutError(
            operation,
            tool=request.tool_name,
            budget=budget,
            entered=entry.entered,
        )

    async def _route(
        self,
        prepared: PreparedEffectPort,
        ctx: StepKernelCtx,
        entry: ProviderEntry,
        operation: str,
    ) -> SyscallResult:
        # The last requirement check and the execution claim share one hold.
        # The hold ends before the provider, so a person or the effect itself
        # does not keep admission.
        async def claim() -> None:
            barrier = current_effect_barrier()
            if barrier is not None:
                await barrier()

        granted = None
        if isinstance(ctx, PreparedEffectAdmission):
            granted = await ctx.admit_prepared_effect(
                prepared.requirements,
                reason=f"Execute the frozen prepared effect for {operation}",
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                refusal_aliases=prepared.refusal_aliases,
                display=prepared.display,
                claim=claim,
            )
        else:
            await claim()
        entry.enter()
        with admitted_scope(granted):
            value = await prepared.invoke(ctx)
        if isinstance(value, SyscallResult):
            return value
        serialized = validate_json_value(
            value,
            location="VFSDispatcher.dispatch provider result",
        )
        return SyscallResult(value=serialized)


def _masked_result(
    result: SyscallResult, resolved: ResolvedSecretArguments | None
) -> SyscallResult:
    if resolved is None:
        return result
    return SyscallResult(
        value=resolved.mask.json(result.value),
        committed_message_ids=result.committed_message_ids,
    )


def _deadline_after_authorization(deadline: LocalDeadline) -> LocalDeadline:
    """Keep the provider's original remaining budget after a human wait."""

    return extend_local_deadline(deadline)
