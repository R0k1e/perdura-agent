"""Prepared kernel effects use current canonical objects before every entry."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, MagicMock, Mock

import anyio
import pytest
from helpers.held_loop_clock import held_loop_clock
from helpers.live_step_contexts import live_step_contexts
from helpers.native_filesystem_views import HeldViewLookup
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.unused_execution import (
    reject_unused_execution_profile,
    reject_unused_file_policy,
)
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.context import (
    ExecutionSettings,
    StepKernelCtx,
)
from perdura.abi.execution.context_operations import ContextOperationPort
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.handle_work import HandleWork, PreparedHandleWork
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallTimedOut,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    operation_outcome_certainty,
)
from perdura.abi.execution.syscall_budget import (
    MIN_SECONDS,
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    SyscallEnforcement,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    KernelOperationAdmission,
    KernelOperationRegistration,
    PluginKernelOpCallable,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    AllPermissionObjects,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
    RuntimeResourcePermissionObject,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.persistence.context.layout import context_runtime_root
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.kernel.config import SyscallLimitConfig
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.work.models import WorkPhase
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.kernel.vfs.policy.syscall_guard import KernelOperationTimeoutError
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from pydantic import BaseModel, ConfigDict

_OWNER = (OwnerScopeKind.CONTEXT, "context-1")


@dataclass
class _Policy:
    context_id: ContextId = field(default_factory=lambda: ContextId("context-1"))
    rules: tuple[ObjectPermissionRule, ...] = ()
    goal_epoch: int = 0
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = ()

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if context_id != self.context_id:
            raise ContextAccessDenied("Permission reader has another actor")
        return ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=context_id,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    instructions="Exercise the prepared boundary",
                    permission_goal_epoch=self.goal_epoch,
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(rules=self.rules),
                        settings=ExecutionSettings(
                            interaction_mode=RunInteractionMode.NON_INTERACTIVE
                        ),
                    ),
                ),
            ),
            sandbox=self.sandbox,
            approval=self.approval,
            network=self.network,
            always_allow=self.always_allow,
        )


async def _require(
    policy: _Policy,
    requirements: tuple[PermissionRequirement, ...],
    *,
    ownership: tuple[PermissionRequirement, ...] = (),
    refusal_aliases: FilesystemRefusalAliases = (),
) -> None:
    decision = await ContextLivePermissions(policy.context_id, policy).resolve(
        requirements, ownership=ownership, refusal_aliases=refusal_aliases
    )
    if decision.denied:
        raise PermissionDeniedError(decision.denied)
    if decision.missing:
        raise PermissionUnavailableError(decision.missing)


class _RecordedOnly:
    """A recorded call that names no secret and posted nothing."""

    committed_message_ids = ()

    def secret_replacements(self, arguments):
        return ()

    def handed_out_replacements(self):
        return ()


class _RecordedOperations(UnexpectedRunOwnedOperations):
    def __init__(self, policy: _Policy):
        self.policy = policy

    async def require_permissions(
        self,
        requirements,
        *,
        reason,
        ownership=(),
        disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases=(),
        display=None,
    ):
        await _require(
            self.policy,
            requirements,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
        )


@dataclass
class _Context:
    policy: _Policy = field(default_factory=_Policy)
    run_id: RunId = field(default_factory=lambda: RunId("run-1"))
    deadline: LocalDeadline = field(
        default_factory=lambda: LocalDeadline(monotonic() + 300)
    )
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("operation-1")
    )
    step_id: StepId = field(default_factory=lambda: StepId("step-1"))
    pending_signals: set[AgentSignal] = field(default_factory=set)
    settings: ExecutionSettings = field(default_factory=ExecutionSettings)

    @property
    def context_id(self):
        return self.policy.context_id

    @property
    def context_lineage(self):
        return (self.context_id,)

    @property
    def workspace_context_id(self):
        return None

    @property
    def live_permissions(self):
        return ContextLivePermissions(self.context_id, self.policy)

    @property
    def run_owned_operations(self):
        return _RecordedOperations(self.policy)

    async def require_permissions(
        self,
        requirements,
        *,
        reason,
        ownership=(),
        disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases=(),
        display=None,
    ):
        await _require(
            self.policy,
            requirements,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
        )


class _FrozenArguments(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    arguments_json: str


def _prepared_operation(
    name: str,
    provider: PluginKernelOpCallable,
    *,
    requirements: tuple[PermissionRequirement, ...] = (),
    ownership: tuple[PermissionRequirement, ...] = (),
    ceiling: SyscallCeiling = SyscallCeiling.INLINE,
    enforcement: SyscallEnforcement = SyscallEnforcement.GUARD,
    admission: KernelOperationAdmission | None = None,
) -> KernelOperationRegistration:
    async def prepare(arguments: JsonObject, ctx: StepKernelCtx) -> PreparedEffectPort:
        frozen = _FrozenArguments(arguments_json=json.dumps(arguments, sort_keys=True))

        async def invoke(execution: StepKernelCtx) -> object:
            return await provider(json.loads(frozen.arguments_json), execution)

        # This recording peer deliberately permits malformed provider returns:
        # the result-projection tests exercise the actual dispatcher boundary.
        effect = Mock(spec=PreparedEffectPort)
        effect.provider_input = frozen
        effect.requirements = requirements
        effect.ownership = ownership
        effect.refusal_aliases = ()
        effect.disclosure = PUBLIC_PERMISSION_DISCLOSURE
        effect.target_evidence = ()
        effect.invoke = AsyncMock(side_effect=invoke)
        return effect

    return kernel_op(
        name,
        provider,
        prepare=prepare,
        ceiling=ceiling,
        enforcement=enforcement,
        admission=admission,
    )


def _rule(
    policy: _Policy, target, level: PermissionLevel, *, identity="operator-rule"
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=identity,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=policy.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _target(owner: ContextId | None = None) -> PermissionRequirement:
    return PermissionRequirement(
        object=RuntimeResourcePermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=ContextId("context-1") if owner is None else owner,
            resource_kind="prepared-test-resource",
            resource_identity=uuid.uuid4().hex,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _outside(path: str = "/srv/effect.txt") -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _endpoint() -> PermissionRequirement:
    return PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.HOST,
            host="effects.example",
            port=443,
        ),
        level=PermissionLevel.READ_WRITE,
    )


class _ProviderRecord(BaseModel):
    """A minimal frozen Pydantic model standing in for a kernel handler's own model."""

    model_config = ConfigDict(frozen=True)

    record_id: str
    count: int


class _Unrepresentable:
    """A plain object with no model, mapping, sequence, or JSON scalar shape."""


async def test_dispatch_projects_a_bare_model_provider_result() -> None:
    """A provider that returns one Pydantic model crosses as that model's own JSON.

    This is the defect shape behind shell history corruption:
    without a projection, pydantic-core validates a bare `BaseModel` against the
    boundary's `list[...]` alias arm by iterating it (`BaseModel.__iter__` yields
    `(field, value)` pairs), silently turning the model into a nested list of pairs
    instead of its own JSON object.
    """

    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> _ProviderRecord:
        del arguments, context
        return _ProviderRecord(record_id="rec-1", count=3)

    dispatcher.register_kernel_op(
        _prepared_operation("tool.model_result", provider),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.model_result"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result == SyscallResult(value={"record_id": "rec-1", "count": 3})


async def test_dispatch_projects_a_list_of_models_provider_result() -> None:
    """A provider that returns a list of models crosses as a list of JSON objects."""

    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> list[_ProviderRecord]:
        del arguments, context
        return [
            _ProviderRecord(record_id="rec-1", count=1),
            _ProviderRecord(record_id="rec-2", count=2),
        ]

    dispatcher.register_kernel_op(
        _prepared_operation("tool.model_list_result", provider),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.model_list_result"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result == SyscallResult(
        value=[
            {"record_id": "rec-1", "count": 1},
            {"record_id": "rec-2", "count": 2},
        ]
    )


async def test_dispatch_projects_a_model_nested_in_a_dict_provider_result() -> None:
    """A provider that returns a model nested inside a plain dict still projects."""

    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> dict[str, object]:
        del arguments, context
        return {"record": _ProviderRecord(record_id="rec-1", count=7), "note": "ok"}

    dispatcher.register_kernel_op(
        _prepared_operation("tool.model_nested_result", provider),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.model_nested_result"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result == SyscallResult(
        value={"record": {"record_id": "rec-1", "count": 7}, "note": "ok"}
    )


async def test_dispatch_refuses_a_provider_result_it_cannot_represent_as_json() -> None:
    """A genuinely unrepresentable provider result is refused loudly, never stringified.

    The boundary projects models; it must not silently widen to accept and
    display-format any other non-JSON object.
    """

    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> _Unrepresentable:
        del arguments, context
        return _Unrepresentable()

    dispatcher.register_kernel_op(
        _prepared_operation("tool.unrepresentable_result", provider),
        owner=_OWNER,
    )

    with pytest.raises(ValueError, match="exact JSON value"):
        await dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("tool.unrepresentable_result"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(),
        )


async def test_registered_provider_returns_one_canonical_syscall_result() -> None:
    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> dict[str, object]:
        assert context.run_id == "run-1"
        return {"answer": 42}

    dispatcher.register_kernel_op(
        _prepared_operation(
            "tool.answer",
            provider,
        ),
        owner=_OWNER,
    )
    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.answer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"question": "life"},
        ),
        _Context(),
    )

    assert result == SyscallResult(value={"answer": 42})


async def test_dispatch_policies_preserve_the_direct_result_shape() -> None:
    dispatcher = VFSDispatcher()

    async def provider(
        arguments: dict[str, object], context: _Context
    ) -> SyscallResult:
        del arguments, context
        return SyscallResult(value="already canonical")

    dispatcher.register_kernel_op(
        _prepared_operation(
            "tool.canonical",
            provider,
        ),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.canonical"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result == SyscallResult(value="already canonical")


async def test_a_slow_syscall_is_stopped_at_its_class_ceiling() -> None:
    """An INLINE provider that does not return is stopped at one second."""

    dispatcher = VFSDispatcher()

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        await anyio.sleep(60)
        return None

    dispatcher.register_kernel_op(
        _prepared_operation("tool.slow", provider),
        owner=_OWNER,
    )

    with pytest.raises(KernelOperationTimeoutError) as exc_info:
        await dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("tool.slow"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(),
        )

    expiry = exc_info.value
    assert expiry.entered is True
    assert expiry.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert expiry.budget.ceiling is SyscallCeiling.INLINE
    # The record tells the time of the provider from that of the runtime.
    assert expiry.details["elapsed_seconds"] >= expiry.budget.allowed_seconds
    assert expiry.details["runtime_seconds"] == 0


async def test_a_declared_class_is_what_bounds_the_call() -> None:
    """A SETTLE provider outlives the INLINE default and still returns."""

    dispatcher = VFSDispatcher()

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        await anyio.sleep(SyscallCeiling.INLINE.seconds or 0)
        return {"completed": True}

    dispatcher.register_kernel_op(
        _prepared_operation("tool.settling", provider, ceiling=SyscallCeiling.SETTLE),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.settling"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result.value == {"completed": True}


async def _dispatched_late(monkeypatch, context: _Context) -> tuple[object, list[str]]:
    """One INLINE call whose admission alone outlives the class ceiling."""

    ran: list[str] = []
    check = _Context.require_permissions

    async def late(self: _Context, *args, **kwargs) -> None:
        await anyio.sleep((SyscallCeiling.INLINE.seconds or 0) * 1.5)
        await check(self, *args, **kwargs)

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        ran.append("provider")
        # Its own work still has most of the ceiling.
        await anyio.sleep((SyscallCeiling.INLINE.seconds or 0) / 4)
        return {"completed": True}

    monkeypatch.setattr(_Context, "require_permissions", late)
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation("tool.undeclared", provider), owner=_OWNER
    )
    request = SyscallRequest(
        name=SyscallName("tool.undeclared"),
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )
    try:
        return (await dispatcher.dispatch(request, context)).value, ran
    except KernelOperationTimeoutError as refusal:
        return refusal, ran


async def test_a_call_admitted_late_still_has_its_whole_default_limit(
    monkeypatch,
) -> None:
    """The Host's own delay is not the work of a tool that declares no class."""

    value, ran = await _dispatched_late(monkeypatch, _Context())
    assert value == {"completed": True}
    assert ran == ["provider"]


async def test_a_limit_the_agent_stated_covers_the_admission(monkeypatch) -> None:
    refusal, ran = await _dispatched_late(
        monkeypatch, _Context(settings=ExecutionSettings(operation_timeout=1.0))
    )
    assert isinstance(refusal, KernelOperationTimeoutError)
    assert refusal.outcome is OperationOutcome.TIMED_OUT
    assert "did not start within its limit of 1 s" in refusal.agent_sentence
    assert ran == []


async def test_code_that_runs_out_during_an_admission_reads_that(monkeypatch) -> None:
    left = RESERVE_SECONDS + (SyscallCeiling.INLINE.seconds or 0) * 1.2
    refusal, ran = await _dispatched_late(
        monkeypatch, _Context(deadline=LocalDeadline(anyio.current_time() + left))
    )
    assert isinstance(refusal, KernelOperationTimeoutError)
    assert refusal.outcome is OperationOutcome.TIMED_OUT
    assert "too little time left" in refusal.agent_sentence
    assert ran == []


async def test_a_local_call_outlives_the_inline_ceiling_and_returns() -> None:
    """Host scheduling of runtime-owned work is not stopped at one second."""

    dispatcher = VFSDispatcher()

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        await anyio.sleep((SyscallCeiling.INLINE.seconds or 0) * 1.5)
        return {"committed": True}

    dispatcher.register_kernel_op(
        _prepared_operation("tool.local", provider, ceiling=SyscallCeiling.LOCAL),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.local"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result.value == {"committed": True}


async def test_a_call_made_too_late_never_reaches_its_provider() -> None:
    dispatcher = VFSDispatcher()
    invoked = False

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        nonlocal invoked
        invoked = True
        return None

    dispatcher.register_kernel_op(
        _prepared_operation("tool.late", provider),
        owner=_OWNER,
    )

    with pytest.raises(KernelOperationTimeoutError) as exc_info:
        await dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("tool.late"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(
                deadline=LocalDeadline(
                    anyio.current_time() + RESERVE_SECONDS + MIN_SECONDS / 2
                )
            ),
        )

    assert invoked is False
    expiry = exc_info.value
    assert expiry.refused is True
    assert expiry.outcome is OperationOutcome.TIMED_OUT


async def test_a_provider_that_bounds_itself_is_not_cancelled_by_the_guard() -> None:
    """The browser's enforcement: the kernel refuses late calls and no more."""

    dispatcher = VFSDispatcher()

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        del arguments, context
        await anyio.sleep((SyscallCeiling.INLINE.seconds or 0) * 2)
        return {"completed": True}

    dispatcher.register_kernel_op(
        _prepared_operation(
            "tool.self_bounded",
            provider,
            enforcement=SyscallEnforcement.PROVIDER,
        ),
        owner=_OWNER,
    )

    result = await dispatcher.dispatch(
        SyscallRequest(
            name=SyscallName("tool.self_bounded"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        _Context(),
    )

    assert result.value == {"completed": True}


class _Entry:
    """Takes the work of a Handle over, as the runner does."""

    def __init__(self) -> None:
        self.handed_over = False
        self._started = False

    async def start(self, work: object) -> None:
        del work
        self._started = True

    async def queue(self, work: object) -> None:
        del work

    def certainty(self, outcome: OperationOutcome) -> OperationOutcomeCertainty:
        return operation_outcome_certainty(
            OperationPhase.SETTLED, outcome, started=self._started
        )

    def hand_over(self, work: object) -> None:
        del work
        self.handed_over = True

    def measured(self, interval: object) -> None:
        raise AssertionError("This work is no shell command")


async def test_waiting_for_admission_spends_none_of_the_rate_window() -> None:
    """Another Context cannot use the same rate slot during a slow admission."""

    factory = VFSDispatcher.factory(
        {"tool.limited": SyscallLimitConfig(rate=1, window_secs=8)}
    )
    admitting = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    class HeldEntry(_Entry):
        async def start(self, work: object) -> None:
            admitting.set()
            await release.wait()
            await super().start(work)

    async def provider(arguments: dict[str, object], context: _Context) -> object:
        calls.append(str(arguments["name"]))
        return {"done": True}

    def dispatch(name: str, entry: _Entry):
        dispatcher = factory()
        dispatcher.register_kernel_op(
            _prepared_operation("tool.limited", provider), owner=_OWNER
        )
        return dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("tool.limited"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"name": name},
            ),
            _Context(),
            entry,
        )

    with held_loop_clock() as clock:
        first = asyncio.create_task(dispatch("first", HeldEntry()))
        await admitting.wait()
        second = asyncio.create_task(dispatch("second", _Entry()))
        try:
            clock.advance(8)
            release.set()
            await first
            await asyncio.sleep(0)
            assert calls == ["first"]
        finally:
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)


async def test_a_cancel_while_the_driver_returns_its_work_still_stops_the_work() -> (
    None
):
    """What `begin` took is released by `run`, however early the cancel comes."""

    held: list[str] = []
    entry = _Entry()

    async def run() -> object:
        try:
            return await anyio.sleep_forever()
        finally:
            held.clear()

    async def begin(ctx: object) -> HandleWork:
        del ctx
        held.append("queued command")
        task = asyncio.current_task()
        assert task is not None
        # Delivered at the next await, which must already belong to `run`.
        task.cancel()
        return HandleWork(handle={}, run=run)

    async def prepare(arguments: JsonObject, ctx: object) -> PreparedHandleWork:
        return PreparedHandleWork(
            provider_input=_FrozenArguments(arguments_json="{}"),
            begin=begin,
            requirements=(),
        )

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "tool.long",
            _never,
            prepare=prepare,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=_OWNER,
    )
    call = asyncio.create_task(
        dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("tool.long"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(),
            entry,
        )
    )
    await asyncio.wait({call})

    assert call.cancelled()
    assert entry.handed_over
    assert held == []


@dataclass
class _RecordedContext(_Context):
    """A context whose calls are recorded by the runner."""

    @property
    def run_owned_operations(self):
        return _RecordedOperations(self.policy)


async def test_queued_work_that_ran_out_of_time_says_that_it_never_started() -> None:
    async def queue(ctx: object, depart: object) -> HandleWork:
        del ctx, depart
        return HandleWork(handle={}, run=anyio.sleep_forever)

    async def prepare(arguments: JsonObject, ctx: object) -> PreparedHandleWork:
        return PreparedHandleWork(
            provider_input=_FrozenArguments(arguments_json="{}"),
            queue=queue,
            timeout_seconds=0.02,
            requirements=(),
        )

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "tool.long",
            _never,
            prepare=prepare,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=_OWNER,
    )
    outcome = await DriverCall(dispatcher, _RecordedContext(), _RecordedOnly()).run(
        SyscallRequest(
            name=SyscallName("tool.long"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        operation_id=OperationId("operation-1"),
        entry=_Entry(),
    )

    assert isinstance(outcome, RecordedSyscallTimedOut)
    assert outcome.error.agent_sentence == (
        "This work ran out of time after 0.02 seconds, before it started"
    )


@pytest.mark.parametrize(
    "silent", [TimeoutError(), OSError(), asyncio.CancelledError()]
)
async def test_work_that_ends_without_a_word_still_ends_with_a_reason(
    silent: BaseException,
) -> None:
    """An exception with no text of its own reaches the runner as an end."""

    async def run() -> object:
        raise silent

    async def begin(ctx: object) -> HandleWork:
        del ctx
        return HandleWork(handle={}, run=run)

    async def prepare(arguments: JsonObject, ctx: object) -> PreparedHandleWork:
        return PreparedHandleWork(
            provider_input=_FrozenArguments(arguments_json="{}"),
            begin=begin,
            requirements=(),
        )

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op(
            "tool.long",
            _never,
            prepare=prepare,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=_OWNER,
    )
    call = DriverCall(dispatcher, _RecordedContext(), _RecordedOnly()).run(
        SyscallRequest(
            name=SyscallName("tool.long"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        operation_id=OperationId("operation-1"),
        entry=_Entry(),
    )
    if isinstance(silent, asyncio.CancelledError):
        # The runner records a raised error as unknown once the effect began.
        with pytest.raises(RuntimeError):
            await call
        return
    outcome = await call

    if isinstance(silent, TimeoutError):
        assert isinstance(outcome, RecordedSyscallTimedOut)
        assert outcome.error.agent_sentence == (
            "This work ran out of time; it had started and may have taken effect"
        )
    else:
        assert isinstance(outcome, RecordedSyscallFailure)
        assert "it did not complete" in outcome.error.agent_sentence
        assert outcome.error.developer.summary == "OSError"


async def _never(arguments: object, context: object) -> object:
    raise AssertionError("Handle work has no direct provider call")


async def test_recorded_boundary_adapter_binds_each_request_to_its_step(
    tmp_path: Path,
) -> None:
    dispatcher = VFSDispatcher()
    seen: list[tuple[StepId, OperationId]] = []

    async def provider(
        arguments: dict[str, object], context: object
    ) -> dict[str, object]:
        step_id = context.step_id
        operation_id = context.operation_id
        seen.append((step_id, operation_id))
        return {"step_id": step_id, "operation_id": operation_id, **arguments}

    dispatcher.register_kernel_op(
        _prepared_operation(
            "tool.bound",
            provider,
        ),
        owner=_OWNER,
    )

    async def refuse_transition(
        arguments: dict[str, object], context: object
    ) -> dict[str, object]:
        del arguments, context
        raise WorkTransitionError(
            "next_phase: illegal WorkItem transition; phase='completed' "
            "trigger='complete' allowed_triggers=('start',)",
            phase=WorkPhase.COMPLETED,
            trigger="complete",
            allowed_triggers=("start",),
        )

    dispatcher.register_kernel_op(
        _prepared_operation(
            "tool.refuse_transition",
            refuse_transition,
        ),
        owner=_OWNER,
    )

    async def resolve_runtime_config(
        plugin_name: str,
    ) -> ToolRuntimeConfigServicePort:
        raise AssertionError(f"unexpected runtime config read: {plugin_name}")

    def resolve_memory_runtime(context_id: ContextId) -> MemoryRuntime | None:
        raise AssertionError("unexpected memory runtime read")

    context_factory = live_step_contexts(
        runtime_root=context_runtime_root(tmp_path, ContextId("context-1")),
        execution_profile_resolver=reject_unused_execution_profile,
        file_policy_resolver=reject_unused_file_policy,
        filesystem_views=HeldViewLookup(),
        run_id=RunId("run-1"),
        context_id=ContextId("context-1"),
        workdir=None,
        private_root=Path(".perdura"),
        filesystem_projection=build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.HOST,
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            roots=ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=Path("."),
                shared=Path("shared"),
            ),
            user_root=(
                ContextFilesystemRoots(
                    workspace_namespace=FilesystemNamespace.HOST,
                    workspace=Path("."),
                    shared=Path("shared"),
                )
            ).workspace,
        ),
        environment_root=Path("."),
        media_inputs_root=Path("media-inputs"),
        shared_dir=None,
        sandbox_profile_resolver=lambda: SandboxProfile(profile_id="test"),
        readonly_resource_roots=(),
        process_boundary_resolver=lambda: ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
        ),
        settings=ExecutionSettings(),
        workspace_context_id=None,
        context_lineage=(ContextId("context-1"),),
        context_operations=MagicMock(spec=ContextOperationPort),
        live_permissions=_Context().live_permissions,
        pending_signals=frozenset(),
        runtime_config_resolver=resolve_runtime_config,
        memory_runtime_resolver=resolve_memory_runtime,
        run_owned_operation_builder=lambda **_values: (
            _RecordedOperations(_Context().policy)
        ),
        gateway_sessions=MagicMock(),
        email_connections=MagicMock(),
        email_operations=MagicMock(),
        im_operations=MagicMock(),
    )

    async def execute(request: SyscallRequest, number: int) -> RecordedSyscallOutcome:
        step_id = StepId(f"step-{number}")
        operation_id = OperationId(f"operation-{number}")
        context = context_factory(
            request=request,
            operation_id=operation_id,
            operation_origin=StepOperationOrigin(step_id=step_id),
            step_id=step_id,
            deadline=LocalDeadline(anyio.current_time() + 30.0),
        )
        return await DriverCall(dispatcher, context, _RecordedOnly()).run(
            request, operation_id=operation_id
        )

    first = await execute(
        SyscallRequest(
            name=SyscallName("tool.bound"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"value": 1},
        ),
        1,
    )
    second = await execute(
        SyscallRequest(
            name=SyscallName("tool.bound"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"value": 2},
        ),
        2,
    )
    refusal = await execute(
        SyscallRequest(
            name=SyscallName("tool.refuse_transition"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        3,
    )

    assert first.result.value == {
        "step_id": "step-1",
        "operation_id": "operation-1",
        "value": 1,
    }
    assert second.result.value == {
        "step_id": "step-2",
        "operation_id": "operation-2",
        "value": 2,
    }
    assert seen == [
        (StepId("step-1"), OperationId("operation-1")),
        (StepId("step-2"), OperationId("operation-2")),
    ]
    assert isinstance(refusal, RecordedSyscallFailure)
    assert refusal.error.code == "work_transition_invalid"
    assert refusal.error.details == {
        "phase": "completed",
        "trigger": "complete",
        "allowed_triggers": ["start"],
    }


def test_two_stops_of_one_declared_call_carry_one_signature() -> None:
    """SYSCALL-GUARD-005: the text carries the class, never what was left.

    An uncaught failure's signature is its exception text, so a number that
    varied between two repeats of one call would make each repeat a new
    signature and defeat the three-in-a-row rule.
    """

    early = SyscallBudget.at(
        LocalDeadline(1_000.0 + 40.0), SyscallCeiling.SETTLE, 1000.0
    )
    late = SyscallBudget.at(
        LocalDeadline(1_000.0 + 12.0), SyscallCeiling.SETTLE, 1000.0
    )
    assert early.remaining_seconds != late.remaining_seconds

    stopped_early = KernelOperationTimeoutError(
        "memory.search_entries", tool="wiki.search", budget=early, entered=True
    )
    stopped_late = KernelOperationTimeoutError(
        "memory.search_entries", tool="wiki.search", budget=late, entered=True
    )

    assert str(stopped_early) == str(stopped_late)
    assert stopped_early.agent_sentence == stopped_late.agent_sentence
    # The operator still gets the numbers, on the details the Agent never reads.
    assert stopped_early.details != stopped_late.details


def _refuse_closed_context(context: object) -> None:
    del context
    raise ContextAccessDenied("Context lineage is closed to dispatch")


@pytest.mark.parametrize("asks", [True, False])
async def test_a_leaving_is_missing_or_denied_before_any_provider_effect(asks):
    context = _Context()
    target = _outside()
    context.policy.approval = (
        ApprovalPolicy.ON_REQUEST if asks else ApprovalPolicy.NEVER
    )
    effects = []

    async def provider(arguments, execution):
        effects.append(execution.context_id)
        return {"effect": "performed"}

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation("effect.run", provider, requirements=(target,)),
        owner=_OWNER,
    )
    expected = PermissionUnavailableError if asks else PermissionDeniedError
    with pytest.raises(expected) as failure:
        await dispatcher.dispatch(
            SyscallRequest(
                name="effect.run",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            context,
        )
    assert failure.value.requirements == (target,)
    assert effects == []


@pytest.mark.parametrize("reverse", [False, True])
async def test_approval_never_denies_a_leaving_despite_a_broad_stored_rule(
    reverse,
):
    context = _Context()
    target = _outside()
    context.policy.approval = ApprovalPolicy.NEVER
    declarations = (
        _rule(
            context.policy,
            AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
            PermissionLevel.READ_WRITE,
            identity="broad",
        ),
        _rule(context.policy, target.object, PermissionLevel.NONE, identity="none"),
    )
    context.policy.rules = tuple(reversed(declarations)) if reverse else declarations
    effects = []

    async def provider(arguments, execution):
        effects.append(True)
        return None

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation("effect.run", provider, requirements=(target,)),
        owner=_OWNER,
    )
    with pytest.raises(PermissionDeniedError):
        await dispatcher.dispatch(
            SyscallRequest(
                name="effect.run",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            context,
        )
    assert effects == []


async def test_an_exact_allow_does_not_authorize_another_leaving():
    context = _Context()
    approved, other = _outside("/srv/approved.txt"), _outside("/srv/other.txt")
    context.policy.always_allow = (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/approved.txt"),
    )
    effects = []

    async def provider(arguments, execution):
        effects.append(arguments)
        return {"ok": True}

    dispatcher = VFSDispatcher()
    for name, requirement in (("effect.approved", approved), ("effect.other", other)):
        dispatcher.register_kernel_op(
            _prepared_operation(name, provider, requirements=(requirement,)),
            owner=_OWNER,
        )
    result = await dispatcher.dispatch(
        SyscallRequest(
            name="effect.approved",
            result_authority=MessageAuthority.RUNTIME,
            arguments={"value": "approved"},
        ),
        context,
    )
    assert result.value == {"ok": True}
    with pytest.raises(PermissionUnavailableError):
        await dispatcher.dispatch(
            SyscallRequest(
                name="effect.other",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            context,
        )
    assert effects == [{"value": "approved"}]


async def test_an_actor_does_not_inherit_another_actors_allow():
    target = _outside()
    first = _Context()
    first.policy.always_allow = (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/effect.txt"),
    )
    other = _Context(policy=_Policy(context_id=ContextId("context-2")))
    effects = []

    async def provider(arguments, execution):
        effects.append(execution.context_id)
        return None

    dispatcher = VFSDispatcher()
    for owner in (_OWNER, (OwnerScopeKind.CONTEXT, "context-2")):
        dispatcher.register_kernel_op(
            _prepared_operation("effect.run", provider, requirements=(target,)),
            owner=owner,
        )
    request = SyscallRequest(
        name="effect.run", result_authority=MessageAuthority.RUNTIME, arguments={}
    )
    await dispatcher.dispatch(request, first)
    with pytest.raises(PermissionUnavailableError):
        await dispatcher.dispatch(request, other)
    assert effects == [first.context_id]


async def test_the_prepared_arguments_survive_caller_mutation_before_admission():
    request_arguments: JsonObject = {"value": "frozen"}

    class MutatingContext(_Context):
        async def require_permissions(self, requirements, **kwargs):
            await super().require_permissions(requirements, **kwargs)
            request_arguments["value"] = "changed"

    async def provider(arguments, execution):
        return arguments

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation("effect.run", provider), owner=_OWNER
    )
    request = SyscallRequest(
        name="effect.run",
        result_authority=MessageAuthority.RUNTIME,
        arguments=request_arguments,
    )
    actual_arguments = request.arguments
    assert isinstance(actual_arguments, dict)
    request_arguments = actual_arguments
    result = await dispatcher.dispatch(request, MutatingContext())
    assert result.value == {"value": "frozen"}
    assert request_arguments == {"value": "changed"}


async def test_an_admission_refusal_precedes_object_authorization_and_effect():
    target = _target()
    effects = []

    async def provider(arguments, execution):
        effects.append(True)
        return None

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation(
            "effect.run",
            provider,
            requirements=(target,),
            admission=_refuse_closed_context,
        ),
        owner=_OWNER,
    )
    with pytest.raises(ContextAccessDenied, match="lineage is closed"):
        await dispatcher.dispatch(
            SyscallRequest(
                name="effect.run",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(),
        )
    assert effects == []


async def test_a_stored_task_rule_does_not_authorize_the_next_effect():
    context = _Context()
    inside = _target()
    context.policy.rules = (
        ObjectPermissionRule(
            id="goal-rule",
            object=inside.object,
            level=PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.TASK,
            owner_context_id=context.context_id,
            goal_epoch=context.policy.goal_epoch,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        ),
    )
    effects = []

    async def provider(arguments, execution):
        effects.append(True)
        return None

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        _prepared_operation("effect.inside", provider, requirements=(inside,)),
        owner=_OWNER,
    )
    inside_request = SyscallRequest(
        name="effect.inside", result_authority=MessageAuthority.RUNTIME, arguments={}
    )
    await dispatcher.dispatch(inside_request, context)
    context.policy.goal_epoch += 1
    await dispatcher.dispatch(inside_request, context)
    leaving = _outside()
    context.policy.always_allow = (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/effect.txt"),
    )
    dispatcher.register_kernel_op(
        _prepared_operation("effect.leave", provider, requirements=(leaving,)),
        owner=_OWNER,
    )
    leave_request = SyscallRequest(
        name="effect.leave", result_authority=MessageAuthority.RUNTIME, arguments={}
    )
    await dispatcher.dispatch(leave_request, context)
    context.policy.always_allow = ()
    with pytest.raises(PermissionUnavailableError):
        await dispatcher.dispatch(leave_request, context)
    assert effects == [True, True, True]
