"""Plugin-visible typed execution-provider registration ports."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from types import MethodType
from typing import TYPE_CHECKING, Concatenate, Protocol, runtime_checkable

from perdura.abi.execution.scope_write import (
    ScopeArgument,
    ScopeJudgement,
    ScopeWriteRow,
    scope_write_row,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling, SyscallEnforcement
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionObject,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.primitive.identities import ContextId, RunId
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from perdura.abi.execution.context import StepKernelCtx
    from perdura.abi.execution.syscall import SyscallResult

# Type-boundary rationale: arguments and context are supplied by the host syscall protocol. Their
# concrete validated schemas vary by operation and are not owned by the plugin
# registration ABI; registration therefore constrains only async callability.
PluginKernelOpCallable = Callable[..., Awaitable[object]]
# A kernel refusal an operation states before its Tool permission is evaluated:
# it raises when the calling context may not run the operation at all, so the
# refusal is never offered as an approval. Same type boundary as above: the
# context is the host's StepKernelCtx.
KernelOperationAdmission = Callable[[object], None]
# The object one call acts on, read from state only the operation's provider
# holds, such as the URL a browser page is on now. Declared on the class beside
# the provider and bound to the same owner, so like the provider it is typed by
# its result only; bound, it takes the call's arguments and the host context.


class PermissionTargetEvidence(BaseModel):
    """Host-authored explanation beside a canonical authorization target."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    object: PermissionObject
    reason: str


@dataclass(frozen=True)
class PreparedEffect[Input: BaseModel]:
    """A provider's immutable validated intent, before an external effect."""

    provider_input: Input
    _execute: Callable[[Input, StepKernelCtx], Awaitable[SyscallResult | JsonValue]]
    requirements: tuple[PermissionRequirement, ...]
    target_evidence: tuple[PermissionTargetEvidence, ...] = ()
    ownership: tuple[PermissionRequirement, ...] = ()
    _close: Callable[[], None] | None = None
    disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE
    refusal_aliases: FilesystemRefusalAliases = ()
    display: RequestDisplay | None = None
    # What it gives lives only in the code that asks: an open file, a session.
    # A call that waits for a person ends with that code, since a later approval
    # would leave something nobody can use. Any other call outlives its code.
    needs_its_code: bool = False

    def __post_init__(self) -> None:
        configuration = type(self.provider_input).model_config
        if not configuration.get("frozen") or configuration.get("extra") != "forbid":
            raise ValueError("Prepared provider input must be a closed frozen model")

    async def invoke(self, ctx: StepKernelCtx) -> SyscallResult | JsonValue:
        return await self._execute(self.provider_input, ctx)

    def close(self) -> None:
        if self._close is not None:
            self._close()


class PreparedEffectPort(Protocol):
    """Expose a packed effect without separating its input/executor type pair."""

    @property
    def provider_input(self) -> BaseModel: ...
    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def target_evidence(self) -> tuple[PermissionTargetEvidence, ...]: ...
    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...
    @property
    def disclosure(self) -> PermissionDisclosureContext: ...
    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...
    @property
    def display(self) -> RequestDisplay | None: ...
    async def invoke(self, ctx: StepKernelCtx) -> SyscallResult | JsonValue: ...
    def close(self) -> None: ...


@runtime_checkable
class CodeBoundEffectPort(Protocol):
    """An effect that says whether only the code that asks can use what it gives."""

    @property
    def needs_its_code(self) -> bool: ...


def effect_needs_its_code(prepared: PreparedEffectPort) -> bool:
    """What the effect says; one that says nothing outlives its code."""

    return isinstance(prepared, CodeBoundEffectPort) and prepared.needs_its_code


# Type-boundary rationale: syscall JSON is decoded by each operation into its
# own closed frozen model. The full Step capabilities remain available for
# prerequisite reads, which must authorize their requirements before access.
type EffectPreparation = Callable[
    [JsonObject, StepKernelCtx], Awaitable[PreparedEffectPort]
]


@dataclass(frozen=True)
class KernelMethodBinding[Owner, Selector, Result, **Arguments]:
    """A class method whose selected argument follows its acquired owner."""

    method: Callable[Concatenate[Owner, Selector, Arguments], Awaitable[Result]]
    selector: Selector
    owner_type: type[Owner]

    def __call__(
        self, owner: Owner, *args: Arguments.args, **kwargs: Arguments.kwargs
    ) -> Awaitable[Result]:
        return self.method(owner, self.selector, *args, **kwargs)

    def bind(self, owner: object) -> Callable[Arguments, Awaitable[Result]]:
        if not isinstance(owner, self.owner_type):
            raise TypeError("Kernel method owner does not match its declaration")
        return partial(self.method, owner, self.selector)


@dataclass(frozen=True)
class KernelPreparationBinding[Owner]:
    """Retain an unbound preparation's owner type until runtime acquisition."""

    method: Callable[[Owner, JsonObject, StepKernelCtx], Awaitable[PreparedEffectPort]]
    owner_type: type[Owner]

    async def __call__(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        raise RuntimeError("Kernel preparation must be bound to its acquired owner")

    def bind(self, owner: object) -> EffectPreparation:
        if not isinstance(owner, self.owner_type):
            raise TypeError("Kernel preparation owner does not match its declaration")
        return partial(self.method, owner)


@dataclass(frozen=True)
class KernelOperationRegistration:
    """One provider and its immutable typed preparation contract."""

    name: str
    provider: PluginKernelOpCallable
    module: str | None = None
    # How long this operation may run inside the Step that calls it, and who
    # stops it. The default holds an undeclared operation to a second. One that
    # only reads or commits runtime-owned state, spawns a local process and
    # returns, or returns a Handle declares `LOCAL`, which the Step alone
    # bounds; an operation that inherently waits declares the class it needs.
    # `PROVIDER` is for the provider whose work a cancelled awaitable does not
    # stop, which must therefore bound itself.
    ceiling: SyscallCeiling = SyscallCeiling.INLINE
    enforcement: SyscallEnforcement = SyscallEnforcement.GUARD
    admission: KernelOperationAdmission | None = None
    # How the scope this operation's arguments carry is judged at dispatch. An
    # operation whose arguments carry no scope declares none.
    scope_argument: ScopeArgument | None = None
    # How the Host derives the object a call acts on when its arguments only
    # identify something the provider holds. The Tool contract still declares
    # the object's kind; this derives its name at dispatch.
    prepare: EffectPreparation | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("KernelOperationRegistration.name must be non-empty")
        if self.module is not None and not self.module.strip():
            raise ValueError(
                "KernelOperationRegistration.module must be non-blank when present"
            )

    def bind_to(self, owner: object) -> KernelOperationRegistration:
        """Bind a class-declared operation to its acquired implementation."""
        prepare = (
            self.prepare.bind(owner)
            if isinstance(self.prepare, KernelPreparationBinding)
            else self.prepare
        )
        if isinstance(self.provider, KernelMethodBinding):
            return replace(
                self,
                provider=self.provider.bind(owner),
                prepare=prepare,
            )
        return replace(
            self,
            provider=MethodType(self.provider, owner),
            prepare=prepare,
        )

    def with_default_module(self, module: str | None) -> KernelOperationRegistration:
        """Adopt the owning declaration's module when this registration omits one.

        The module identifies the declaring surface; authorization comes from
        the operation's typed preparation.
        """

        if self.module is not None or module is None:
            return self
        return replace(self, module=module)


def kernel_op(
    name: str,
    provider: PluginKernelOpCallable,
    *,
    module: str | None = None,
    ceiling: SyscallCeiling = SyscallCeiling.INLINE,
    enforcement: SyscallEnforcement = SyscallEnforcement.GUARD,
    admission: KernelOperationAdmission | None = None,
    scope_argument: ScopeArgument | None = None,
    prepare: EffectPreparation | None = None,
) -> KernelOperationRegistration:
    return KernelOperationRegistration(
        name=name,
        provider=provider,
        module=module,
        ceiling=ceiling,
        enforcement=enforcement,
        admission=admission,
        scope_argument=scope_argument,
        prepare=prepare,
    )


def scope_write_rows(
    registrations: Iterable[KernelOperationRegistration], *, module: str
) -> tuple[ScopeWriteRow, ...]:
    """The scoped statement writes one module's page documents.

    One row per identity-judged declaration registered under `module`, so the
    page states exactly what the dispatch policy reads.
    """

    rows = {
        row.operation: row
        for row in (
            scope_write_row(registration.module, registration.scope_argument)
            for registration in registrations
            if registration.scope_argument is not None
            and registration.scope_argument.judged is ScopeJudgement.IDENTITY
            and registration.module is not None
            and (
                registration.module == module
                or registration.module.startswith(f"{module}.")
            )
        )
    }
    return tuple(rows[name] for name in sorted(rows))


@runtime_checkable
class PluginKernelOpRegistrar(Protocol):
    """Owner-scoped implementations for declared Agent-visible kernel ops."""

    def ops(self) -> Sequence[KernelOperationRegistration]: ...


@runtime_checkable
class PluginKernelOpRuntimeOwner(Protocol):
    """Separate inert registration from an explicitly demanded runtime owner."""

    @property
    def acquired_registrar(self) -> PluginKernelOpRegistrar | None: ...

    def acquire_runtime_registrar(self) -> PluginKernelOpRegistrar: ...


@runtime_checkable
class FrozenExecutionRegistrarSource(Protocol):
    """The registrar a source Run's frozen contribution chain already acquired.

    Runs are retired, so nothing implements this Protocol on current hosts;
    retained for v0.1.4 plugin import compatibility.
    """

    def resolve_frozen_execution_registrar(
        self, source_run_id: RunId, operation_name: str
    ) -> PluginKernelOpRegistrar | None: ...


@runtime_checkable
class ContextExecutionRegistrarSource(Protocol):
    """Every registrar the calling Context's Plugin views already acquired.

    A CodeRun's call runs on the Context's configuration as it is when the
    call is made, so work a call started may be owned by a view of an earlier
    configuration. The owner of a still-pending effect is one of these; none
    is constructed by this read.
    """

    def acquired_execution_registrars(
        self, operation_name: str
    ) -> tuple[PluginKernelOpRegistrar, ...]: ...


@runtime_checkable
class PluginKernelOpShutdown(Protocol):
    """Optional owner-shutdown capability for stateful execution providers."""

    async def shutdown(self) -> None: ...


class ContextReleaseIntent(StrEnum):
    """Why the Host is releasing one Context's live resources.

    ``DEPARTURE`` is archive and every other close that drops the Context.
    ``HOST_EXIT`` is the Host leaving while that Context stays. A provider
    that keeps a durable lease drops it only on departure. On host exit it
    releases the live resource from its owner shutdown and leaves the lease.
    """

    DEPARTURE = "departure"
    HOST_EXIT = "host_exit"


_CONTEXT_RELEASE_INTENT: ContextVar[ContextReleaseIntent] = ContextVar(
    "perdura_context_release_intent",
    default=ContextReleaseIntent.DEPARTURE,
)


def context_release_intent() -> ContextReleaseIntent:
    """The release intent of the close currently running on this task."""

    return _CONTEXT_RELEASE_INTENT.get()


@contextmanager
def bind_context_release_intent(intent: ContextReleaseIntent) -> Iterator[None]:
    """Bind ``intent`` for the closes this task runs inside the block.

    A Context archive runs on the residency task and does not enter this
    block, so it still departs. A Host exit binds ``HOST_EXIT`` only around
    its own close, and that binding is not visible to an archive already
    running on another task.
    """

    token: Token[ContextReleaseIntent] = _CONTEXT_RELEASE_INTENT.set(intent)
    try:
        yield
    finally:
        _CONTEXT_RELEASE_INTENT.reset(token)


@runtime_checkable
class PluginKernelOpContextScope(Protocol):
    """Optional per-Context bracket for a provider holding Context-scoped background work.

    An execution provider is host-resident and owner-scoped, so background
    work it starts for one Context outlives that Context unless something releases
    it. A provider that keeps such work declares this pair: the Host opens
    the scope when the Context becomes resident and releases it when the Context
    departs, and the provider commits nothing for a released Job until the
    Host opens its scope again.
    """

    async def open_context(self, context_id: ContextId) -> None: ...

    async def release_context(self, context_id: ContextId) -> None: ...


@runtime_checkable
class PluginKernelOpRunScope(Protocol):
    """Optional per-Run release for a provider holding Run-scoped work.

    A Context-scoped release is not enough for work whose only reader is the Run
    that started it: that Task can reach a terminal phase while its Context keeps
    running, and the work would then go on with nobody able to read its
    result. A provider that keeps such work declares this, and the Host calls
    it once when the Run ends.
    """

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None: ...


@runtime_checkable
class PluginKernelOpProcessScope(Protocol):
    """Optional release of what the resident process of an Agent's code held.

    Code runs without a Run in one process per Context, and its CodeRuns share
    what one of them opened. A provider that keeps such work for code declares
    this, and the Host calls it once when that process ends.
    """

    async def release_process(self, context_id: ContextId) -> None: ...


__all__ = [
    "CodeBoundEffectPort",
    "ContextExecutionRegistrarSource",
    "ContextReleaseIntent",
    "EffectPreparation",
    "FrozenExecutionRegistrarSource",
    "KernelMethodBinding",
    "KernelOperationAdmission",
    "KernelOperationRegistration",
    "KernelPreparationBinding",
    "PermissionTargetEvidence",
    "PluginKernelOpCallable",
    "PluginKernelOpContextScope",
    "PluginKernelOpProcessScope",
    "PluginKernelOpRegistrar",
    "PluginKernelOpRunScope",
    "PluginKernelOpRuntimeOwner",
    "PluginKernelOpShutdown",
    "PreparedEffect",
    "PreparedEffectPort",
    "bind_context_release_intent",
    "context_release_intent",
    "effect_needs_its_code",
    "kernel_op",
]
