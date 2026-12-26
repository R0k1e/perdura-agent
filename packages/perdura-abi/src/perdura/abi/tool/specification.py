"""Shared agent-visible tool invocation contracts.

Architecture boundary: docs/architecture/agent-visible-tool-surfaces.md.
This module owns contract-derived tool/handle surface fields; it does not own
mailbox projection semantics or data-plane rendering.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Literal

from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority, require_record_authority
from perdura.abi.plugin.interaction_protocol import (
    INTERACTION_REQUEST_HANDLE_TYPES,
    InteractionIntent,
)
from perdura.abi.tool.availability import AVAILABLE, CallableAvailability
from perdura.abi.tool.bounds import DeclaredBound
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.abi.tool.released_call import ReleasedCall
from perdura.abi.tool.shape_documentation import ShapeDoc, ShapeFieldDoc
from perdura.primitive.secret_input import SecretInput
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_serializer,
    field_validator,
    model_validator,
)


class ToolCallKind(StrEnum):
    """How a visible tool call is executed."""

    LOCAL = "local"
    SYSCALL = "syscall"
    HANDLE_FACTORY = "handle_factory"
    EXTERNAL = "external"


class ToolReturnKind(StrEnum):
    """Machine-visible result category for a tool call."""

    NONE = "none"
    VALUE = "value"
    HANDLE = "handle"
    HANDLE_COLLECTION = "handle_collection"
    ASYNC_HANDLE = "async_handle"
    ARTIFACT = "artifact"
    MESSAGE_REF = "message_ref"


class ToolResultEmission(StrEnum):
    """Whether a visible Tool result Message is emitted."""

    EMIT = "emit"
    # SUPPRESS declares that the callable emits no visible tool_result fact at
    # all. It is reserved for terminal control-plane operations (e.g. suspend)
    # whose sole observable outcome is a lifecycle fact (task.waiting); a
    # tool_result would duplicate that authority and, for a parked task, feed
    # the pending inbox and self-wake the actor.
    SUPPRESS = "suppress"


class ToolGist(StrEnum):
    """What the ``tool_result`` row of one callable says, as its author declared.

    ``VALUE``: the gist is the return value. For a result the Agent called
    the callable to see (a read, a search, a listing, the result of work it
    started) and for one that is small by contract (an after-state, an id, a
    path, a status, a Handle). ``DIGEST``: the callable supplies the gist,
    built with ``perdura.abi.tool.gist``, for a result that looking at is
    optional. A callable that emits a row states one of the two; there is no
    default.
    """

    VALUE = "value"
    DIGEST = "digest"


def _undeclared_gist_message(label: str) -> str:
    return (
        f"{label} emits a tool_result row but does not declare its gist; "
        "declare gist=ToolGist.VALUE when the row is the return value (what the "
        "Agent called it to see, or small by contract), or gist=ToolGist.DIGEST "
        "and return a ToolCallOutcome built with perdura.abi.tool.gist when "
        "looking at the result is optional"
    )


def _require_declared_gist(
    label: str, *, emission: ToolResultEmission, gist: ToolGist | None
) -> None:
    if emission is ToolResultEmission.SUPPRESS:
        if gist is not None:
            raise ValueError(
                f"{label} declares result_emission SUPPRESS, which mints no "
                f"tool_result row, and also declares gist {gist.value!r}; a "
                "callable with no row has no gist"
            )
        return
    if gist is None:
        raise ValueError(_undeclared_gist_message(label))


class ModuleTier(StrEnum):
    """How a module presents itself in the static ``[Capabilities]`` block.

    Declared once, where the module is registered; a child module takes its
    parent's tier unless it declares its own.

    Every module lists the names of its Tools; the tier decides which Tools
    the catalog also prints with their signature and description, the same
    contract ``man(module)`` carries.

    - ``CONTRACT``: every Tool is printed with its signature.
    - ``OVERVIEW``: no Tool is printed with its signature.
    - ``STANDARD``: each Tool's own ``ToolTier`` decides.

    A Handle method's signature follows ``HandleSpec.catalog_signed_methods``
    whatever the tier of the module that reaches it.
    """

    CONTRACT = "contract"
    OVERVIEW = "overview"
    STANDARD = "standard"


class ToolTier(StrEnum):
    """Whether a Tool in a standard module is stated with its signature.

    A tier never removes a name: a ``NAMED`` Tool is still listed, and its
    contract is read from ``man()``. The owning module's ``ModuleTier``
    decides instead when that module is a contract or an overview module.
    """

    SIGNED = "signed"
    NAMED = "named"


class CallableExecutionKind(StrEnum):
    """Declared execution route for one agent-visible callable.

    This is the coarse start-validation category shared by tools and handle
    methods. It answers a single question: does the callable cross the kernel
    boundary and require a declared+installed kernel op (``KERNEL_CALL``), or is
    it a side-effect-free value constructor that never touches host state
    (``PURE_CONSTRUCTOR``)?
    """

    KERNEL_CALL = "kernel_call"
    PURE_CONSTRUCTOR = "pure_constructor"


class CallableExecutionSpec(BaseModel):
    """Frozen shared execution route for one agent-visible callable.

    Used by both ``ToolSpec`` and ``HandleMethodSpec`` as the single semantic
    authority for how a visible callable is executed.

    - ``KERNEL_CALL`` requires a non-empty ``kernel_ops`` set naming every kernel
      operation the callable may cross into. A callable that dispatches to more
      than one syscall (e.g. ``task.create`` reaching ``task_fork`` or
      ``task_publish``) names all of them.
    - ``PURE_CONSTRUCTOR`` requires an empty ``kernel_ops`` set: it may not call
      the kernel. The carrier spec additionally enforces value-only,
      side-effect-free construction constraints.
    """

    model_config = ConfigDict(frozen=True)

    kind: CallableExecutionKind
    kernel_ops: frozenset[str] = frozenset()

    @field_serializer("kernel_ops")
    def _serialize_kernel_ops(self, kernel_ops: frozenset[str]) -> list[str]:
        # frozenset is not JSON-native. Emit a sorted list so both
        # model_dump(mode="python") and mode="json" stay json.dumps-serializable
        # (the sandbox patch-config write does model_dump(mode="python") + json.dumps)
        # and deterministic. Deserialization validates the list back into a frozenset.
        return sorted(kernel_ops)

    @model_validator(mode="after")
    def _validate_route(self) -> CallableExecutionSpec:
        if self.kind is CallableExecutionKind.KERNEL_CALL:
            if not self.kernel_ops:
                raise ValueError(
                    "CallableExecutionSpec[KERNEL_CALL] requires a non-empty "
                    "kernel_ops set"
                )
            if any(not op for op in self.kernel_ops):
                raise ValueError(
                    "CallableExecutionSpec[KERNEL_CALL] kernel_ops members must "
                    f"all be non-empty; got {sorted(self.kernel_ops)!r}"
                )
        if self.kind is CallableExecutionKind.PURE_CONSTRUCTOR and self.kernel_ops:
            raise ValueError(
                "CallableExecutionSpec[PURE_CONSTRUCTOR] must not declare "
                f"kernel_ops; got {sorted(self.kernel_ops)!r}"
            )
        return self


def _validate_pure_constructor_carrier(
    *,
    label: str,
    return_kind: ToolReturnKind,
) -> None:
    """Enforce value-construction constraints on a carrier.

    ``PURE_CONSTRUCTOR`` callables must return a plain value and must not carry
    a kernel route. Handle and future-handle returns are rejected implicitly
    because they are not ``VALUE`` returns.
    """
    if return_kind is not ToolReturnKind.VALUE:
        raise ValueError(
            f"{label} declares PURE_CONSTRUCTOR execution but return_kind="
            f"{return_kind.value!r}; pure constructors must return "
            f"{ToolReturnKind.VALUE.value!r}"
        )


DEFERRED_MUTATING_NONE: frozenset[str] = frozenset(
    {
        "LocatorHandle.blur",
        "LocatorHandle.check",
        "LocatorHandle.clear",
        "LocatorHandle.click",
        "LocatorHandle.dblclick",
        "LocatorHandle.dispatch_event",
        "LocatorHandle.drag_to",
        "LocatorHandle.fill",
        "LocatorHandle.focus",
        "LocatorHandle.hover",
        "LocatorHandle.press",
        "LocatorHandle.press_sequentially",
        "LocatorHandle.scroll_into_view_if_needed",
        "LocatorHandle.select_text",
        "LocatorHandle.set_checked",
        "LocatorHandle.tap",
        "LocatorHandle.type",
        "LocatorHandle.uncheck",
        "PageHandle.bring_to_front",
        "PageHandle.clear_console_messages",
        "PageHandle.clear_page_errors",
        "PageHandle.emulate_media",
        "PageHandle.set_viewport_size",
        "KeyboardHandle.down",
        "KeyboardHandle.up",
        "KeyboardHandle.insert_text",
        "KeyboardHandle.press",
        "KeyboardHandle.type",
        "MouseHandle.move",
        "MouseHandle.down",
        "MouseHandle.up",
        "MouseHandle.click",
        "MouseHandle.dblclick",
        "MouseHandle.wheel",
        "TouchscreenHandle.tap",
    }
)
"""The one named exception to "a mutating callable returns its after-state".

To be removed when the browser after-state package lands. It names the browser callables that still declare no return: the
generated Playwright ``LocatorHandle`` and ``PageHandle`` actions, which answer
what Playwright answers. ``HandleSpec`` honours an entry only while the
method is still a mutating callable that returns nothing, and refuses an entry that no
longer needs it, so this list empties itself as the browser declarations are fixed and
cannot silently outlive them. It is not an allow-list: any other mutating callable that
declares no return is refused.
"""


def _signature_returns_none(signature: str) -> bool:
    _head, arrow, tail = signature.rpartition("->")
    return bool(arrow) and tail.strip() == "None"


def declares_no_return(*, return_kind: ToolReturnKind, signature: str) -> bool:
    """Whether a callable says it returns nothing, by kind or by signature text."""

    return return_kind is ToolReturnKind.NONE or _signature_returns_none(signature)


def _mutation_without_after_state_message(label: str) -> str:
    return (
        f"{label} changes something (effect MUTATE) but declares that it returns "
        "nothing; return the after-state as a plain dict named by a Shape, or "
        "declare the callable OBSERVE if it changes nothing"
    )


class ToolSpec(BaseModel):
    """Frozen source of truth for one agent-visible tool.

    ``signature`` is public agent-facing contract text, not an internal helper.
    It must state:

    - executable async vs synchronous call syntax explicitly
    - argument types explicitly
    - return type explicitly

    For complex payloads, expand the structural shape inline until the first
    call is self-sufficient.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    name: str
    module: str = ""
    description: str
    tier: ToolTier
    signature: str
    availability: CallableAvailability = CallableAvailability()
    secret_parameters: tuple[str, ...] = ()
    secret_inputs: tuple[SecretInput, ...] = ()
    source: str = "builtin"
    owner: str = ""
    call_kind: ToolCallKind
    return_kind: ToolReturnKind
    execution: CallableExecutionSpec | None = None
    result_emission: ToolResultEmission = ToolResultEmission.EMIT
    gist: ToolGist | None = None
    handle_type: str = ""
    bounds: tuple[DeclaredBound, ...] = Field(default=(), exclude=True)
    """The constants this top-level tool's Agent-facing texts state as ``${name}``.

    Module-owned tools declare bounds on ``ModuleDocs`` instead. Excluded from
    dump: a row holds a live module object, and the snapshot stores filled text.
    """
    external_ref_path: tuple[str, ...] = ()
    executor: str = ""
    effect: ToolEffect = ToolEffect.MUTATE
    released_as: tuple[ReleasedCall, ...] = ()
    """The calls of a release whose work this Tool does, the closest one first."""
    result_authority: MessageAuthority
    """The standing of what a call returns: ``RUNTIME`` for the runtime's own
    record, ``EXTERNAL`` for content read from outside it. Its tool-result and
    readiness rows resolve to this authority."""

    @field_validator("result_authority")
    @classmethod
    def _validate_result_authority(cls, value: MessageAuthority) -> MessageAuthority:
        return require_record_authority(value)

    @model_validator(mode="after")
    def _validate_contract(self) -> ToolSpec:
        if not self.name:
            raise ValueError("ToolSpec.name must be non-empty")
        if not self.description:
            raise ValueError(f"ToolSpec[{self.qualified_name}].description is empty")
        if not self.signature:
            raise ValueError(f"ToolSpec[{self.qualified_name}].signature is empty")
        if self.signature.startswith(("async ", "sync ")):
            raise ValueError(
                f"ToolSpec[{self.qualified_name}].signature must use await for "
                "asynchronous calls and no prefix for synchronous calls"
            )
        if self.return_kind in {
            ToolReturnKind.HANDLE,
            ToolReturnKind.HANDLE_COLLECTION,
            ToolReturnKind.ASYNC_HANDLE,
        }:
            if not self.handle_type:
                raise ValueError(
                    f"ToolSpec[{self.qualified_name}] returns a handle but has no handle_type"
                )
        if self.return_kind not in {
            ToolReturnKind.HANDLE,
            ToolReturnKind.HANDLE_COLLECTION,
            ToolReturnKind.ASYNC_HANDLE,
        }:
            if self.handle_type:
                raise ValueError(
                    f"ToolSpec[{self.qualified_name}] declares handle_type for non-handle return"
                )
        if (
            self.execution is not None
            and self.execution.kind is CallableExecutionKind.PURE_CONSTRUCTOR
        ):
            _validate_pure_constructor_carrier(
                label=f"ToolSpec[{self.qualified_name}]",
                return_kind=self.return_kind,
            )
        if (
            self.effect is ToolEffect.MUTATE
            and self.result_emission is not ToolResultEmission.SUPPRESS
            and declares_no_return(
                return_kind=self.return_kind, signature=self.signature
            )
        ):
            raise ValueError(
                _mutation_without_after_state_message(
                    f"ToolSpec[{self.qualified_name}]"
                )
            )
        _require_declared_gist(
            f"ToolSpec[{self.qualified_name}]",
            emission=self.result_emission,
            gist=self.gist,
        )
        return self

    def released_names(self) -> tuple[str, ...]:
        return tuple(released.name for released in self.released_as)

    @property
    def qualified_name(self) -> str:
        if not self.module:
            return self.name
        return f"{self.module}.{self.name}"


class HandleLifecycleKind(StrEnum):
    """How a handle participates in ownership and runtime cleanup.

    This is the single authority for what happens to a handle when the Python
    runtime is replaced: ``RESOURCE`` names an external runtime object owned
    by a host-resident driver (a persistent shell session, a browser session,
    a background download) that outlives the sandboxed Python runtime; restore
    queries that driver and reclaims the object for the current Task instead
    of assuming it died with the runtime. ``DURABLE_CONTROL`` names a
    kernel-persisted object that survived, and ``LOGICAL_VIEW`` names a
    derived view; a pure attribute-produced view can rebuild its immutable identity
    without acquiring a resource, while other logical views are dropped.
    """

    RESOURCE = "resource"
    DURABLE_CONTROL = "durable_control"
    LOGICAL_VIEW = "logical_view"


class HandleMethodExecutorKind(StrEnum):
    """Execution route for one handle method."""

    KERNEL_CALL = "kernel_call"
    PYTHON_HANDLER = "python_handler"


_HANDLE_METHOD_SIGNATURE_PATTERN = re.compile(
    r"^(?:async\s+def|def)\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
)
"""A Handle method is a method declaration, not a call on an invented receiver.

Matches the two declaration forms a Handle method takes: ``async def <name>(...)`` for
the common case, ``def <name>(...)`` for the one synchronous method the tree carries
today. The captured group is the declared method name, compared against
``HandleMethodSpec.name`` so a declaration can never drift from the name it registers
under.
"""


class HandleMethodSpec(BaseModel):
    """Frozen source of truth for one handle method.

    Public handle-method signatures use executable ``await`` syntax, an
    explicit return type, and inline structural payload expansion when the
    first call would otherwise require a local type lookup.

    Carries no catalog flag of its own: a Protocol supplies the same method
    to many Handle types, so whether the static catalog prints a method's
    signature and description is declared per Handle type, in
    ``HandleSpec.catalog_signed_methods``.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    signature: str
    availability: CallableAvailability = CallableAvailability()
    secret_parameters: tuple[str, ...] = ()
    secret_inputs: tuple[SecretInput, ...] = ()
    """The call needs no Tool authority: it acts only on what this caller's
    own authorized calls produced, such as a read of the Agent's own browser
    page. Every kernel operation it makes proceeds without consulting rules."""
    executor_kind: HandleMethodExecutorKind
    return_kind: ToolReturnKind
    result_emission: ToolResultEmission = ToolResultEmission.EMIT
    gist: ToolGist | None = None
    return_handle_type: str = ""
    kernel_ops: frozenset[str] = frozenset()
    payload_mode: str = ""
    closes_fd: bool = False
    effect: ToolEffect = ToolEffect.MUTATE
    result_authority: MessageAuthority
    """The standing of what a call returns, as ``ToolSpec.result_authority``."""

    @field_validator("result_authority")
    @classmethod
    def _validate_result_authority(cls, value: MessageAuthority) -> MessageAuthority:
        return require_record_authority(value)

    @field_serializer("kernel_ops")
    def _serialize_kernel_ops(self, kernel_ops: frozenset[str]) -> list[str]:
        return sorted(kernel_ops)

    @model_validator(mode="after")
    def _validate_contract(self) -> HandleMethodSpec:
        if not self.name:
            raise ValueError("HandleMethodSpec.name must be non-empty")
        if not self.description:
            raise ValueError(f"HandleMethodSpec[{self.name}].description is empty")
        if not self.signature:
            raise ValueError(f"HandleMethodSpec[{self.name}].signature is empty")
        match = _HANDLE_METHOD_SIGNATURE_PATTERN.match(self.signature)
        if match is None:
            raise ValueError(
                f"HandleMethodSpec[{self.name}].signature must be a 'def' or "
                f"'async def' method declaration carrying no receiver; "
                f"signature={self.signature!r}"
            )
        declared_name = match.group(1)
        if declared_name != self.name:
            raise ValueError(
                f"HandleMethodSpec[{self.name}].signature declares a different "
                f"method name {declared_name!r}"
            )
        if (
            self.executor_kind is HandleMethodExecutorKind.KERNEL_CALL
            and not self.kernel_ops
        ):
            raise ValueError(
                f"HandleMethodSpec[{self.name}] uses KERNEL_CALL without kernel_ops"
            )
        if any(not operation for operation in self.kernel_ops):
            raise ValueError(
                f"HandleMethodSpec[{self.name}] kernel_ops members must be non-empty; "
                f"got {sorted(self.kernel_ops)!r}"
            )
        if self.return_kind in {
            ToolReturnKind.HANDLE,
            ToolReturnKind.HANDLE_COLLECTION,
            ToolReturnKind.ASYNC_HANDLE,
        }:
            if not self.return_handle_type:
                raise ValueError(
                    f"HandleMethodSpec[{self.name}] returns a handle but has no return_handle_type"
                )
        if self.return_kind not in {
            ToolReturnKind.HANDLE,
            ToolReturnKind.HANDLE_COLLECTION,
            ToolReturnKind.ASYNC_HANDLE,
        }:
            if self.return_handle_type:
                raise ValueError(
                    f"HandleMethodSpec[{self.name}] declares return_handle_type for non-handle return"
                )
        # A Handle method's result_emission does not silence its row (only a
        # ToolSpec's does), so every Handle method states what its row says.
        if self.gist is None:
            raise ValueError(_undeclared_gist_message(f"HandleMethodSpec[{self.name}]"))
        return self

    @property
    def execution(self) -> CallableExecutionSpec | None:
        """Canonical shared execution route for this method.

        This is the single canonical accessor other layers read. Python handlers
        may declare multiple kernel dependencies even though their local
        callable remains the execution entrypoint.
        """
        if self.kernel_ops:
            return CallableExecutionSpec(
                kind=CallableExecutionKind.KERNEL_CALL,
                kernel_ops=self.kernel_ops,
            )
        return None


class HandleProjectionSource(StrEnum):
    """Where a projected field's value is read from, and in what order.

    The agent-visible handle line prefers semantic identity fields and falls
    back to detail fields. Each declared field names the lookup order it needs.
    """

    IDENTITY_THEN_DETAILS = "identity_then_details"
    DETAILS_THEN_IDENTITY = "details_then_identity"
    IDENTITY_ONLY = "identity_only"
    DETAILS_ONLY = "details_only"


class HandleProjectionSelect(StrEnum):
    """How a scalar field decides fallback and inclusion.

    - ``TRUTHY``: the source lookup is an ``or`` chain; the field is kept only
      when the resolved value is truthy.
    - ``PRESENT``: the source lookup falls back only when the primary value is
      ``None`` or the empty string, and the field is kept unless the resolved
      value is ``None`` or empty. This preserves ``False`` and ``0`` values that
      an ``or`` chain would drop.
    """

    TRUTHY = "truthy"
    PRESENT = "present"


class HandleProjectionFieldKind(StrEnum):
    """Discriminator for the projected-field union."""

    SCALAR = "scalar"
    BOOL = "bool"
    FLAG_SUMMARY = "flag_summary"
    VECTOR_SUMMARY = "vector_summary"


class HandleScalarProjection(BaseModel):
    """One scalar field projected onto the agent-visible handle line.

    The source value passes through unchanged, so ``type_text`` states the
    type of the JSON value it is emitted as; the state Shape reads it.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[HandleProjectionFieldKind.SCALAR] = HandleProjectionFieldKind.SCALAR
    display_key: str
    source_key: str = ""
    source: HandleProjectionSource = HandleProjectionSource.IDENTITY_THEN_DETAILS
    select: HandleProjectionSelect = HandleProjectionSelect.TRUTHY
    clip: int = 0
    type_text: str = "str"

    @property
    def resolved_source_key(self) -> str:
        return self.source_key or self.display_key


class HandleBoolProjection(BaseModel):
    """A field kept only when the source value is a real ``bool``."""

    model_config = ConfigDict(frozen=True)

    kind: Literal[HandleProjectionFieldKind.BOOL] = HandleProjectionFieldKind.BOOL
    display_key: str
    source_key: str = ""
    source: HandleProjectionSource = HandleProjectionSource.DETAILS_ONLY

    @property
    def resolved_source_key(self) -> str:
        return self.source_key or self.display_key


class HandleFlagSummaryProjection(BaseModel):
    """A comma-joined summary of the enabled capability flags.

    Each flag is ``(source_key, label)``. The value is read identity-then-details
    (falling back only on ``None``) and the label is emitted when the value is
    exactly ``True``. The field is dropped when no flag is enabled.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[HandleProjectionFieldKind.FLAG_SUMMARY] = (
        HandleProjectionFieldKind.FLAG_SUMMARY
    )
    display_key: str
    flags: tuple[tuple[str, str], ...]


class HandleVectorSummaryProjection(BaseModel):
    """A clipped head-summary of a details list plus its total length.

    Emits ``display_key`` (the clipped, ``sep``-joined first ``head`` items) and
    ``count_key`` (the list length) when the details value is a non-empty
    list/tuple.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal[HandleProjectionFieldKind.VECTOR_SUMMARY] = (
        HandleProjectionFieldKind.VECTOR_SUMMARY
    )
    source_key: str
    display_key: str
    count_key: str
    head: int
    sep: str = " "
    clip: int = 0


HandleProjectionField = Annotated[
    HandleScalarProjection
    | HandleBoolProjection
    | HandleFlagSummaryProjection
    | HandleVectorSummaryProjection,
    Field(discriminator="kind"),
]


class HandleProjectionSpec(BaseModel):
    """Declarative projection for one handle family's agent-visible line.

    ``kinds`` names the display kinds this projection applies to. When empty the
    kernel derives the single kind from the handle type. ``fields`` is projected
    in declaration order, which is the order the fields appear on the line.
    """

    model_config = ConfigDict(frozen=True)

    kinds: tuple[str, ...] = ()
    fields: tuple[HandleProjectionField, ...] = ()


class HandleStateSpec(BaseModel):
    """Frozen source of truth for handle state projection.

    The projection is also the one author of the Handle's state Shape
    (``perdura.abi.tool.projection_shape.handle_state_shape``): the
    ``[Handles]`` row, ``state()["details"]`` and a mutating method's
    after-state are that Shape. ``field_descriptions`` documents its keys for
    ``man()`` and ``always_present`` names the keys the projection always
    emits; every other key appears only when the Handle has something to show.
    """

    model_config = ConfigDict(frozen=True)

    projection: HandleProjectionSpec = Field(default_factory=HandleProjectionSpec)
    field_descriptions: tuple[tuple[str, str], ...] = ()
    always_present: tuple[str, ...] = ()


class HandleProtocolKind(StrEnum):
    ASYNC_RESULT = "async_result"
    CANCELLABLE = "cancellable"
    OBSERVABLE = "observable"
    HISTORICAL = "historical"
    MESSAGE_ENDPOINT = "message_endpoint"
    INTERACTION_ENDPOINT = "interaction_endpoint"
    REPLY_ANCHOR = "reply_anchor"
    SESSION = "session"


def _protocol_kernel_method(
    name: str,
    *,
    description: str,
    signature: str,
    kernel_op: str,
    gist: ToolGist | None,
    result_authority: MessageAuthority,
    return_kind: ToolReturnKind = ToolReturnKind.VALUE,
    return_handle_type: str = "",
    effect: ToolEffect = ToolEffect.MUTATE,
) -> HandleMethodSpec:
    return HandleMethodSpec(
        name=name,
        description=description,
        signature=signature,
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=return_kind,
        gist=gist,
        return_handle_type=return_handle_type,
        kernel_ops=frozenset((kernel_op,)),
        result_authority=result_authority,
        effect=effect,
    )


def _protocol_python_method(
    name: str,
    *,
    description: str,
    signature: str,
    gist: ToolGist,
    result_authority: MessageAuthority,
    return_kind: ToolReturnKind = ToolReturnKind.VALUE,
    return_handle_type: str = "",
) -> HandleMethodSpec:
    return HandleMethodSpec(
        name=name,
        description=description,
        signature=signature,
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=return_kind,
        gist=gist,
        return_handle_type=return_handle_type,
        result_authority=result_authority,
    )


class AsyncResultProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.ASYNC_RESULT] = HandleProtocolKind.ASYNC_RESULT
    required_identity_fields: tuple[str, ...] = ("operation_id",)
    method: HandleMethodSpec | None = None
    """A named reader method; without one the Handle is read by ``await``.

    A Handle class that defines ``get`` and cannot be awaited is read by that
    ``get``, and its class states it here.
    """
    gist: ToolGist | None = None
    """The row form of the awaited result."""
    result_authority: MessageAuthority
    """The standing of the awaited result, as ``ToolSpec.result_authority``."""
    return_handle_type: str = ""
    """Handle type returned by ``await`` when the awaited result is a Handle."""

    @model_validator(mode="after")
    def _validate_result_authority(self) -> AsyncResultProtocol:
        require_record_authority(self.result_authority)
        if (
            self.method is not None
            and self.method.result_authority is not self.result_authority
        ):
            raise ValueError(
                "AsyncResultProtocol.method declares another result authority; "
                f"protocol={self.result_authority.value!r} "
                f"method={self.method.result_authority.value!r}"
            )
        return self

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        return () if self.method is None else (self.method,)

    def get_method(self) -> HandleMethodSpec:
        """The contract of a ``get`` the Handle class defines to read the result."""

        return _protocol_kernel_method(
            "get",
            description=(
                "Read the terminal result of this asynchronous operation. "
                "Each handle declares the shape its own get method returns."
            ),
            signature="async def get() -> object",
            kernel_op="operation.result.read",
            gist=self.gist,
            result_authority=self.result_authority,
        )

    def reader(self) -> HandleMethodSpec:
        """How the result is read: the named method, else ``await`` itself."""

        if self.method is not None:
            return self.method
        return _protocol_kernel_method(
            "__await__",
            description="Wait for the terminal result of this asynchronous operation.",
            signature=f"def __await__() -> {self.return_handle_type or 'object'}",
            kernel_op="operation.result.read",
            gist=self.gist,
            result_authority=self.result_authority,
            return_kind=(
                ToolReturnKind.HANDLE
                if self.return_handle_type
                else ToolReturnKind.VALUE
            ),
            return_handle_type=self.return_handle_type,
            effect=ToolEffect.OBSERVE,
        )


class CancellableProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.CANCELLABLE] = HandleProtocolKind.CANCELLABLE
    required_identity_fields: tuple[str, ...] = ("operation_id",)
    operation: str
    method: HandleMethodSpec | None = None

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        if self.method is not None:
            if self.method.name != "cancel":
                raise ValueError("CancellableProtocol.method must be named 'cancel'")
            return (self.method,)
        return (
            _protocol_kernel_method(
                "cancel",
                description="Cancel this running asynchronous operation.",
                signature="async def cancel() -> ControlStatusDict",
                kernel_op=self.operation,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
                return_kind=ToolReturnKind.VALUE,
            ),
        )


class ObservableProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.OBSERVABLE] = HandleProtocolKind.OBSERVABLE
    required_identity_fields: tuple[str, ...] = ()
    operation: str
    method: HandleMethodSpec | None = None
    gist: ToolGist | None = None
    """The row form of the default ``observe``; a Handle that keeps it states one."""

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        if self.method is not None:
            if self.method.name != "observe":
                raise ValueError("ObservableProtocol.method must be named 'observe'")
            return (self.method,)
        return (
            _protocol_kernel_method(
                "observe",
                description="Observe current work content without consuming its result.",
                signature="async def observe() -> object",
                kernel_op=self.operation,
                gist=self.gist,
                result_authority=MessageAuthority.RUNTIME,
            ),
        )


class HistoricalProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.HISTORICAL] = HandleProtocolKind.HISTORICAL
    required_identity_fields: tuple[str, ...] = ()
    operation: str
    method: HandleMethodSpec | None = None
    gist: ToolGist | None = None
    """The row form of the default ``history``; a Handle that keeps it states one."""

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        if self.method is not None:
            if self.method.name != "history":
                raise ValueError("HistoricalProtocol.method must be named 'history'")
            return (self.method,)
        return (
            _protocol_kernel_method(
                "history",
                description="Read bounded past execution content.",
                signature="async def history(*, limit: int = 50) -> list[object]",
                kernel_op=self.operation,
                gist=self.gist,
                result_authority=MessageAuthority.RUNTIME,
            ),
        )


class MessageEndpointProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.MESSAGE_ENDPOINT] = (
        HandleProtocolKind.MESSAGE_ENDPOINT
    )
    required_identity_fields: tuple[str, ...] = ("channel_id",)
    send_operation: str
    messages_operation: str
    thread_operation: str | None = None
    send_method: HandleMethodSpec | None = None
    messages_method: HandleMethodSpec | None = None
    thread_method: HandleMethodSpec | None = None

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        if self.send_method is not None and self.send_method.name != "send":
            raise ValueError("MessageEndpointProtocol.send_method must be named 'send'")
        if self.messages_method is not None and self.messages_method.name != "messages":
            raise ValueError(
                "MessageEndpointProtocol.messages_method must be named 'messages'"
            )
        methods = (
            self.send_method
            or _protocol_kernel_method(
                "send",
                description=(
                    "Send a persisted message through this endpoint and return "
                    "its receipt."
                ),
                signature="async def send(text: str | OpaqueSecretRef) -> object",
                kernel_op=self.send_operation,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            self.messages_method
            or _protocol_kernel_method(
                "messages",
                description="Read bounded persisted messages for this endpoint.",
                signature=(
                    "async def messages(*, limit: int = 50, "
                    "cursor: str | None = None) -> MessagesPageDict"
                ),
                kernel_op=self.messages_operation,
                gist=ToolGist.DIGEST,
                result_authority=MessageAuthority.EXTERNAL,
            ),
        )
        if self.thread_operation is None:
            if self.thread_method is not None:
                raise ValueError(
                    "MessageEndpointProtocol.thread_method requires thread_operation"
                )
            return methods
        if self.thread_method is not None and self.thread_method.name != "thread":
            raise ValueError(
                "MessageEndpointProtocol.thread_method must be named 'thread'"
            )
        return (
            *methods,
            self.thread_method
            or _protocol_kernel_method(
                "thread",
                description="Read a bounded rooted reply thread for this endpoint.",
                signature=(
                    "async def thread(*, reply_to: object | None = None, "
                    "limit: int = 50, cursor: str | None = None) -> object"
                ),
                kernel_op=self.thread_operation,
                gist=ToolGist.DIGEST,
                result_authority=MessageAuthority.EXTERNAL,
            ),
        )


# One `PermissionRequest`, field for field: each requirement names one
# permission object, as a refusal's guide publishes it, and the level asked
# for. The model forbids extra keys, so this text is the call the validator
# accepts.
_PERMISSION_REQUEST_UNION = (
    "{requirements: list[{object: dict[str, object], "
    "level: Literal['read', 'read_write']}], reason: str}"
)

_REQUEST_APPROVAL_DESCRIPTION = (
    "Ask the user to grant permissions: one call asks for every permission in "
    "the list and returns one request Handle.\n"
    "\n"
    "permissions is a list of permission dicts, written as a denial's "
    "error publishes them. Each one is settled by what already decides it. A "
    "permission the effective policy allows is approved at once and one it "
    "denies is denied at once, with no prompt. A permission an unanswered "
    "request of this Context already asks for is not asked again. The rest go on "
    "one new approval card on this channel, and one answer decides every "
    "permission on that card.\n"
    "\n"
    "The returned Handle is on the policy's denial when the policy denied any "
    "listed permission; otherwise on the new card; otherwise on the unanswered "
    "request that already asks for the first waiting permission; otherwise on "
    "the policy's approval. Its decision is true of every permission on the "
    "request it names, and any other request this call touched answers "
    "through its own reply. A granted permission applies to newly created "
    "sessions. An Agent that is not a member of this channel is refused."
)


class InteractionEndpointProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.INTERACTION_ENDPOINT] = (
        HandleProtocolKind.INTERACTION_ENDPOINT
    )
    required_identity_fields: tuple[str, ...] = ("channel_id",)
    receiver: str = "handle"

    @model_validator(mode="after")
    def _validate_receiver(self) -> InteractionEndpointProtocol:
        if not self.receiver.isidentifier():
            raise ValueError(
                "InteractionEndpointProtocol.receiver must be an identifier; "
                f"receiver={self.receiver!r}"
            )
        return self

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        # `receiver` no longer appears in a signature: CAP-008 writes every
        # Handle method as a method declaration inside its Handle's class
        # block, carrying no receiver. The field is kept only as the
        # identifier this Protocol was historically bound to; it plays no
        # role in the methods this function now builds.
        input_field_type = (
            "{key: NotRequired[str], label: NotRequired[str], "
            "description: NotRequired[str], required: NotRequired[bool], "
            "multiline: NotRequired[bool], default: NotRequired[str]}"
        )
        opaque_ref_field_type = (
            "{key: NotRequired[str], name: NotRequired[str], "
            "label: NotRequired[str], description: NotRequired[str], "
            "required: NotRequired[bool]}"
        )
        choice_option_type = "{value: str, label: str, description: NotRequired[str]}"
        return (
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_approval",
                gist=ToolGist.VALUE,
                description=(_REQUEST_APPROVAL_DESCRIPTION),
                signature=(
                    "def request_approval("
                    f"permissions: list[{_PERMISSION_REQUEST_UNION}]) -> "
                    f"{INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.APPROVAL]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.APPROVAL
                ],
            ),
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_confirmation",
                gist=ToolGist.VALUE,
                description=(
                    "Ask the person a yes/no question on a card; the answer changes no "
                    "permission. body= adds the few lines they need to decide."
                ),
                signature=(
                    "def request_confirmation(question: str, *, body: str = '', "
                    f"comment_placeholder: str = '') -> {INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.CONFIRMATION]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.CONFIRMATION
                ],
            ),
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_input",
                gist=ToolGist.VALUE,
                description="Ask the person to fill in plain fields on a card.",
                signature=(
                    "def request_input(question: str, "
                    f"fields: list[str | {input_field_type}], *, body: str = '') -> "
                    f"{INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.COLLECT_INPUT]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.COLLECT_INPUT
                ],
            ),
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_secret",
                gist=ToolGist.VALUE,
                description=(
                    "Ask the person for secret values on a card; returns opaque secret refs."
                ),
                signature=(
                    "def request_secret(question: str, "
                    f"fields: list[str | {opaque_ref_field_type}], *, body: str = '') -> "
                    f"{INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.COLLECT_SECRET]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.COLLECT_SECRET
                ],
            ),
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_choice",
                gist=ToolGist.VALUE,
                description=(
                    "Ask the person to pick one option on a card; they may also type an answer."
                ),
                signature=(
                    "def request_choice(question: str, "
                    f"options: list[str | {choice_option_type}], *, body: str = '') -> "
                    f"{INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.CHOOSE_ONE]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.CHOOSE_ONE
                ],
            ),
            _protocol_python_method(
                result_authority=MessageAuthority.RUNTIME,
                name="request_choices",
                gist=ToolGist.VALUE,
                description=(
                    "Ask the person to pick any of several options on a card; they may also type an answer."
                ),
                signature=(
                    "def request_choices(question: str, "
                    f"options: list[str | {choice_option_type}], *, body: str = '') -> "
                    f"{INTERACTION_REQUEST_HANDLE_TYPES[InteractionIntent.CHOOSE_MANY]}"
                ),
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                return_handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    InteractionIntent.CHOOSE_MANY
                ],
            ),
        )


class ReplyAnchorProtocol(BaseModel):
    """Marker capability for a Handle that owns one canonical reply MessageId."""

    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.REPLY_ANCHOR] = HandleProtocolKind.REPLY_ANCHOR
    required_identity_fields: tuple[str, ...] = ("message_id",)

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        return ()


class SessionProtocol(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal[HandleProtocolKind.SESSION] = HandleProtocolKind.SESSION
    required_identity_fields: tuple[str, ...] = ()
    close_operation: str
    method: HandleMethodSpec | None = None

    def methods(self) -> tuple[HandleMethodSpec, ...]:
        if self.method is not None:
            if self.method.name != "close":
                raise ValueError("SessionProtocol.method must be named 'close'")
            return (self.method,)
        return (
            _protocol_kernel_method(
                "close",
                description="Close this stateful session.",
                signature="async def close() -> ControlStatusDict",
                kernel_op=self.close_operation,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
                return_kind=ToolReturnKind.VALUE,
            ),
        )


HandleProtocolSpec = Annotated[
    AsyncResultProtocol
    | CancellableProtocol
    | ObservableProtocol
    | HistoricalProtocol
    | MessageEndpointProtocol
    | InteractionEndpointProtocol
    | ReplyAnchorProtocol
    | SessionProtocol,
    Field(discriminator="kind"),
]


class HandleStateResult(BaseModel):
    """Frozen JSON-safe local observation returned by every handle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    identity: JsonObject
    reference: ReferenceState
    session: SessionState | None = None
    result: ResultState | None = None
    summary: str
    details: JsonObject = Field(default_factory=dict)

    def states(self) -> HandleStates:
        """Return the capability states this observation carries.

        The wire shape keeps them flat beside identity and summary; every
        reader that asks what the capabilities say goes through this so the
        answer has one form.
        """

        return HandleStates(
            reference=self.reference,
            session=self.session,
            result=self.result,
        )


def handle_state_contract(*, operation_backed: bool = False) -> HandleMethodSpec:
    """Build the universal side-effect-free flat Handle state contract."""

    return HandleMethodSpec(
        name="state",
        description=(
            "Read this Handle's current state as a dict; returns at once. "
            "current=False means the fields are the last ones received."
        ),
        signature="async def state() -> dict",
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        kernel_ops=(
            frozenset({OperationOperation.STATE_READ.value})
            if operation_backed
            else frozenset()
        ),
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )


HANDLE_STATE_RESULT_SHAPE = ShapeDoc(
    name="HandleStateResultDict",
    summary="A flat dict with the fields declared by this Handle's state shape.",
    fields=(
        ShapeFieldDoc(
            name="reference",
            type_text="str",
            description="Whether this reference is present, gone or unknown.",
        ),
        ShapeFieldDoc(
            name="session",
            type_text="str",
            required=False,
            description="Open, closed or crashed, for a session Handle.",
        ),
        ShapeFieldDoc(
            name="outcome",
            type_text="str | None",
            required=False,
            description="The recorded Operation outcome, or None while it runs.",
        ),
        ShapeFieldDoc(
            name="elapsed_seconds",
            type_text="int",
            required=False,
            description="Whole seconds from Operation request to observation or settlement.",
        ),
        ShapeFieldDoc(
            name="deadline_seconds",
            type_text="int | None",
            required=False,
            description="The declared Operation deadline in seconds, or None.",
        ),
        ShapeFieldDoc(
            name="read",
            type_text="bool",
            required=False,
            description="Whether the Context read the Operation's terminal result.",
        ),
    ),
)
"""Common fields of the flat state result; each Handle declares its own fields."""


class HandleDisclosureTier(StrEnum):
    """Whether one code block can fall between acquiring a Handle and calling it.

    Decides, once per Handle type, whether every one of that type's methods
    carries its signature and description in the resident block (``RESIDENT``)
    or its name alone (``CHAIN``). See ``DISCLOSURE-RULES-002``
    (docs/architecture/agent-visible-tool-surfaces.md): an acquisition-mode
    guide chain fires only after a Handle type first becomes reachable in the
    Task namespace, so it cannot have arrived by the time a block that both
    acquires a Handle and calls it was authored.
    """

    RESIDENT = "resident"
    CHAIN = "chain"


class HandleAttributeSpec(BaseModel):
    """One pure synchronous property producing a concrete Handle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    description: str = Field(min_length=1)
    return_handle_type: str = Field(min_length=1)

    @property
    def signature(self) -> str:
        return f"{self.name}: {self.return_handle_type}"


class HandleSpec(BaseModel):
    """Frozen source of truth for one agent-visible handle type."""

    model_config = ConfigDict(frozen=True)

    native_identity_kind: HandleIdentityKind | None = None
    """Host-produced asynchronous identity represented by this declared Handle."""

    availability: CallableAvailability = CallableAvailability()
    handle_type: str
    description: str
    resource_type: str
    identity_fields: tuple[str, ...]
    tier: HandleDisclosureTier
    """Which disclosure tier every method of this Handle type belongs to.

    Required with no default: a new ``HandleSpec`` cannot be declared without
    stating whether a step boundary falls between acquiring it and calling it
    (``DISCLOSURE-RULES-002``). ``_handle_capability``
    (``packages/perdura-abi/src/perdura/abi/tool/catalog.py``) is the one reader.
    """
    protocols: tuple[HandleProtocolSpec, ...] = ()
    custom_methods: tuple[HandleMethodSpec, ...] = ()
    attributes: tuple[HandleAttributeSpec, ...] = ()
    visible_prefix: str
    """The path this handle occupies in the agent-visible module tree.

    Every method is named ``<visible_prefix>.<method name>``, and that name is
    what a Step's ``ToolCallRecord`` records. A handle registered under a Tool
    module states that module, or that module extended by its own concept
    segment; a top-level handle states one root segment. The registry checks
    the prefix against the module the handle was registered under, which is the
    only place both facts are known.
    """

    state: HandleStateSpec = Field(default_factory=HandleStateSpec)
    lifecycle_kind: HandleLifecycleKind = HandleLifecycleKind.RESOURCE
    catalog_signed_methods: tuple[str, ...] = ()
    """The methods whose signature and description the static catalog prints.

    The Handle's counterpart of ``ToolTier.SIGNED``: a declaration at
    registration, read by ``perdura.abi.tool.catalog``. A method named here is
    printed beneath its Handle type's names; every other method is a name
    whose contract ``man()`` holds. Kept to the calls Agents make without
    looking them up first.
    """
    omitted_methods: tuple[str, ...] = ()
    """Method names this snapshot omits from ``methods``.

    Empty on the registered class contract. A per-Job snapshot copies the
    spec with the names a withdrawn surface no longer offers, so catalog,
    ``man()`` and live getattr share one membership.
    """
    result_read_later: bool = False
    """Whether this Handle yields a result that is read later.

    Derived at registration by ``registered`` -- from the Handle class being a
    ``ResultCapability``, or the spec declaring the AsyncResult protocol --
    and never written by hand. ``ContractRegistry`` accepts an
    ``ASYNC_HANDLE`` producer only for a target that states it.
    """
    released_as: Mapping[str, tuple[ReleasedCall, ...]] = Field(default_factory=dict)
    """By method, the calls of a release whose work it does, the closest first."""
    contract_shared_with: str | None = None
    """The other Handle type whose methods this Handle shares by name.

    Read by the folded catalog (``perdura.abi.tool.catalog``): a method of
    this Handle whose name the named type also declares is listed as that
    type's, and the entry states only the names that differ. Each type's own
    signature stays in ``man()``.
    """

    def registered(self, *, result_capability: bool) -> HandleSpec:
        """This spec as registration states it, with ``result_read_later`` derived.

        ``result_capability`` is whether the Handle class is a
        ``ResultCapability``; a spec that declares the AsyncResult protocol
        yields a result read later whatever its class.
        """

        declares_async_result = any(
            protocol.kind is HandleProtocolKind.ASYNC_RESULT
            for protocol in self.protocols
        )
        return self.model_copy(
            update={"result_read_later": result_capability or declares_async_result}
        )

    @computed_field
    @property
    def methods(self) -> tuple[HandleMethodSpec, ...]:
        declared = tuple(
            method for protocol in self.protocols for method in protocol.methods()
        )
        combined = (*declared, *self.custom_methods)
        if self.omitted_methods:
            omitted = frozenset(self.omitted_methods)
            combined = tuple(
                method for method in combined if method.name not in omitted
            )
        if any(method.name == "state" for method in combined):
            return combined
        return (
            *combined,
            handle_state_contract(
                operation_backed=(
                    self.result_reader() is not None
                    and "operation_id" in self.identity_fields
                )
            ),
        )

    def read_by_get(self) -> HandleSpec:
        """This spec with ``get`` as the reader its AsyncResult protocol left open."""

        return self.model_copy(
            update={
                "protocols": tuple(
                    protocol.model_copy(update={"method": protocol.get_method()})
                    if isinstance(protocol, AsyncResultProtocol)
                    and protocol.method is None
                    else protocol
                    for protocol in self.protocols
                )
            }
        )

    def result_reader(self) -> HandleMethodSpec | None:
        """The declared asynchronous reader, none for a Handle without one."""
        protocol = next(
            (item for item in self.protocols if isinstance(item, AsyncResultProtocol)),
            None,
        )
        return None if protocol is None else protocol.reader()

    def _require_mutations_to_return_their_after_state(self) -> None:
        deferred_here = {
            name.partition(".")[2]
            for name in DEFERRED_MUTATING_NONE
            if name.partition(".")[0] == self.handle_type
        }
        methods = {method.name: method for method in self.methods}
        for method in methods.values():
            if method.effect is not ToolEffect.MUTATE or not declares_no_return(
                return_kind=method.return_kind, signature=method.signature
            ):
                continue
            if method.name in deferred_here:
                continue
            raise ValueError(
                _mutation_without_after_state_message(
                    f"HandleSpec[{self.handle_type}].{method.name}"
                )
            )
        for name in sorted(deferred_here):
            method = methods.get(name)
            if (
                method is not None
                and method.effect is ToolEffect.MUTATE
                and declares_no_return(
                    return_kind=method.return_kind, signature=method.signature
                )
            ):
                continue
            raise ValueError(
                f"HandleSpec[{self.handle_type}].{name} is on the browser deferral "
                "list (DEFERRED_MUTATING_NONE) but no longer needs it; delete the "
                "entry together with the declaration fix"
            )

    @model_validator(mode="after")
    def _validate_contract(self) -> HandleSpec:
        if not self.handle_type:
            raise ValueError("HandleSpec.handle_type must be non-empty")
        if not self.description:
            raise ValueError(f"HandleSpec[{self.handle_type}].description is empty")
        if not self.resource_type:
            raise ValueError(f"HandleSpec[{self.handle_type}].resource_type is empty")
        if len(set(self.catalog_signed_methods)) != len(self.catalog_signed_methods):
            raise ValueError(
                f"HandleSpec[{self.handle_type}].catalog_signed_methods repeats a "
                f"method; catalog_signed_methods={self.catalog_signed_methods!r}"
            )
        segments = self.visible_prefix.split(".")
        if not all(
            segment.isidentifier() and segment.islower() for segment in segments
        ):
            raise ValueError(
                f"specification.py:HandleSpec[{self.handle_type}].visible_prefix must "
                "be a lowercase dotted module path; "
                f"visible_prefix={self.visible_prefix!r}"
            )
        protocol_kinds: set[HandleProtocolKind] = set()
        for protocol in self.protocols:
            if protocol.kind in protocol_kinds:
                raise ValueError(
                    f"HandleSpec[{self.handle_type}] duplicates protocol "
                    f"{protocol.kind.value!r}"
                )
            protocol_kinds.add(protocol.kind)
            if isinstance(protocol, AsyncResultProtocol):
                # The awaited result states its row form as a named reader would.
                protocol.reader()
            missing = set(protocol.required_identity_fields) - set(self.identity_fields)
            if missing:
                raise ValueError(
                    f"HandleSpec[{self.handle_type}] protocol "
                    f"{protocol.kind.value!r} requires identity fields "
                    f"{sorted(missing)!r}"
                )
            if (
                isinstance(protocol, ReplyAnchorProtocol)
                and self.identity_fields != protocol.required_identity_fields
            ):
                raise ValueError(
                    f"HandleSpec[{self.handle_type}] reply_anchor requires exact "
                    f"identity_fields={protocol.required_identity_fields!r}; "
                    f"actual={self.identity_fields!r}"
                )
        method_names: set[str] = set()
        for method in self.methods:
            if method.name in method_names:
                raise ValueError(
                    f"HandleSpec[{self.handle_type}] duplicates method {method.name!r}"
                )
            method_names.add(method.name)
        attribute_names: set[str] = set()
        for attribute in self.attributes:
            if attribute.name in attribute_names or attribute.name in method_names:
                raise ValueError(
                    f"HandleSpec[{self.handle_type}] duplicate or colliding attribute {attribute.name!r}"
                )
            attribute_names.add(attribute.name)
        undeclared = set(self.catalog_signed_methods) - (method_names - {"state"})
        if undeclared:
            raise ValueError(
                f"HandleSpec[{self.handle_type}].catalog_signed_methods names "
                f"methods the Handle does not declare: {sorted(undeclared)!r}"
            )
        self._require_mutations_to_return_their_after_state()
        return self


def handle_method_contract(
    name: str,
    *,
    description: str,
    signature: str,
    executor_kind: HandleMethodExecutorKind,
    return_kind: ToolReturnKind,
    availability: CallableAvailability = AVAILABLE,
    gist: ToolGist | None = None,
    result_emission: ToolResultEmission = ToolResultEmission.EMIT,
    return_handle_type: str = "",
    kernel_ops: frozenset[str] = frozenset(),
    effect: ToolEffect = ToolEffect.MUTATE,
    result_authority: MessageAuthority,
    secret_inputs: tuple[SecretInput, ...] = (),
) -> HandleMethodSpec:
    """Build one class-local handle method semantic contract."""

    return HandleMethodSpec(
        result_authority=result_authority,
        availability=availability,
        name=name,
        description=description,
        signature=signature,
        result_emission=result_emission,
        gist=gist,
        return_handle_type=return_handle_type,
        kernel_ops=kernel_ops,
        executor_kind=executor_kind,
        return_kind=return_kind,
        effect=effect,
        secret_inputs=secret_inputs,
    )


def handle_python_contract(
    name: str,
    *,
    description: str,
    signature: str,
    gist: ToolGist | None = None,
    result_emission: ToolResultEmission = ToolResultEmission.EMIT,
    return_kind: ToolReturnKind = ToolReturnKind.VALUE,
    return_handle_type: str = "",
    kernel_ops: frozenset[str] = frozenset(),
    effect: ToolEffect = ToolEffect.MUTATE,
    result_authority: MessageAuthority,
) -> HandleMethodSpec:
    """Build an in-process Python handler method contract."""

    return handle_method_contract(
        name,
        result_authority=result_authority,
        description=description,
        signature=signature,
        result_emission=result_emission,
        gist=gist,
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=return_kind,
        return_handle_type=return_handle_type,
        kernel_ops=kernel_ops,
        effect=effect,
    )


__all__ = [
    "DEFERRED_MUTATING_NONE",
    "HANDLE_STATE_RESULT_SHAPE",
    "AsyncResultProtocol",
    "CallableExecutionKind",
    "CallableExecutionSpec",
    "CancellableProtocol",
    "HandleAttributeSpec",
    "HandleBoolProjection",
    "HandleDisclosureTier",
    "HandleFlagSummaryProjection",
    "HandleLifecycleKind",
    "HandleMethodExecutorKind",
    "HandleMethodSpec",
    "HandleProjectionField",
    "HandleProjectionFieldKind",
    "HandleProjectionSelect",
    "HandleProjectionSource",
    "HandleProjectionSpec",
    "HandleScalarProjection",
    "HandleSpec",
    "HandleStateResult",
    "HandleStateSpec",
    "HandleVectorSummaryProjection",
    "HistoricalProtocol",
    "InteractionEndpointProtocol",
    "MessageEndpointProtocol",
    "ModuleTier",
    "ObservableProtocol",
    "ReplyAnchorProtocol",
    "SessionProtocol",
    "ToolCallKind",
    "ToolEffect",
    "ToolGist",
    "ToolResultEmission",
    "ToolReturnKind",
    "ToolSpec",
    "ToolTier",
    "handle_method_contract",
    "handle_python_contract",
    "handle_state_contract",
]
