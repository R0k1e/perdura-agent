"""Plugin-author handle base classes and deterministic method binding."""

from __future__ import annotations

import inspect
import re
from abc import ABCMeta
from collections.abc import Awaitable, Callable, Mapping
from typing import ClassVar, overload

from perdura.abi.execution.current_context import (
    get_sandbox_ctx,
    get_sandbox_ctx_optional,
)
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.tool_invocation import get_tool_invoker
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import Tool, returned_value
from perdura.abi.tool.gist import digest_outcome, gist_of
from perdura.abi.tool.handle_status import (
    HandleCapability,
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
    handle_state_summary,
)
from perdura.abi.tool.resource_closed import ResourceClosed, closed_resource_sentence
from perdura.abi.tool.specification import (
    HandleBoolProjection,
    HandleFlagSummaryProjection,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSelect,
    HandleProjectionSource,
    HandleScalarProjection,
    HandleSpec,
    HandleStateResult,
    HandleVectorSummaryProjection,
)
from perdura.abi.tool.submitted_handle import submitting_or_awaitable
from perdura.primitive.identities import ContextId, OperationId, RunId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr


def _handle_spec(handle_cls: type[BaseHandle]) -> HandleSpec:
    spec = getattr(handle_cls, "contract", None)
    if not isinstance(spec, HandleSpec):
        raise KeyError(
            "handle contract missing HandleSpec; "
            f"class={handle_cls.__module__}.{handle_cls.__qualname__}"
        )
    return spec


def _method_spec(handle_cls: type[BaseHandle], method_name: str) -> HandleMethodSpec:
    spec = _handle_spec(handle_cls)
    for method in spec.methods:
        if method.name == method_name:
            return method
    raise KeyError(f"{spec.handle_type}.{method_name} is not declared in HandleSpec")


def _require_snapshot_declares_method(handle: BaseHandle, method_name: str) -> None:
    """Refuse a method the Step snapshot omitted from this Handle type.

    The live class contract is process-global. A NON_INTERACTIVE Job omits
    collect and choose from its snapshot; getattr must agree with that
    membership, otherwise the catalog hides a name the type still binds.
    """

    ctx = get_sandbox_ctx_optional()
    if ctx is None:
        return
    snapshot = getattr(ctx, "tool_docs_snapshot", None)
    if snapshot is None:
        return
    spec = next(
        (
            item
            for item in snapshot.handle_specs
            if item.handle_type == type(handle).__name__
        ),
        None,
    )
    if spec is None:
        return
    for method in spec.methods:
        if method.name == method_name and (
            not method.availability.own_context
            or handle.identity_data().get("context_id") == ctx.context_id
        ):
            return
    raise AttributeError(
        f"{type(handle).__name__!r} object has no attribute {method_name!r}"
    )


def require_selected_handle_attribute(handle: BaseHandle, name: str) -> None:
    """A pure property obeys the same selected snapshot as method dispatch."""
    ctx = get_sandbox_ctx_optional()
    if ctx is None or ctx.tool_docs_snapshot is None:
        return
    snapshot = ctx.tool_docs_snapshot
    spec = next(
        (
            item
            for item in snapshot.handle_specs
            if item.handle_type == type(handle).__name__
        ),
        None,
    )
    if spec is not None and any(
        attribute.name == name
        and any(
            target.handle_type == attribute.return_handle_type
            for target in snapshot.handle_specs
        )
        for attribute in spec.attributes
    ):
        return
    raise AttributeError(f"{type(handle).__name__!r} object has no attribute {name!r}")


_LOCAL_STATE_METHOD = "state"
_REFERENT_REMOVAL_METHOD = "delete"
_SESSION_END_METHOD = "close"


def ends_an_ended_session(handle: BaseHandle, method_name: str) -> bool:
    """Whether the call is `close` on a session its owner already closed.

    The ending already satisfies the call's postcondition, so it dispatches
    nothing and answers ``already_ended``, whatever the Handle type.
    """

    return (
        method_name == _SESSION_END_METHOD
        and isinstance(handle, SessionHandle)
        and handle.session is not SessionState.OPEN
    )


async def _already_ended(*_args: object, **_kwargs: object) -> JsonObject:
    return control_status(ControlState.ALREADY_ENDED)


def require_dispatchable_handle(handle: BaseHandle, method_name: str) -> None:
    """Refuse every call a handle's object can no longer serve.

    This is the one gate every handle-method route passes through, so a
    precondition declared here holds for the declared ``__call__`` route and the
    static kernel route alike. Each capability answers for itself and each
    refusal names a different next action: a gone referent cannot be replaced, a
    crashed session can, and a session its owner ended is neither - it simply
    starts no further work. ``delete`` still dispatches against a gone referent
    because absence already satisfies its postcondition, ``close`` is admitted
    on a closed session for the same reason and answers without dispatching,
    and an unreachable authority refuses nothing, because calling is the only
    way left to find out.
    """

    spec = _handle_spec(type(handle))
    if (
        handle.reference is ReferenceState.GONE
        and method_name != _REFERENT_REMOVAL_METHOD
    ):
        raise ValueError(
            f"{spec.handle_type}.{method_name}: this reference is gone; no call ran. Stop using this Handle."
        )
    if method_name == _LOCAL_STATE_METHOD:
        return
    if not isinstance(handle, SessionHandle):
        return
    if handle.session is SessionState.OPEN:
        return
    if ends_an_ended_session(handle, method_name):
        return
    raise ResourceClosed(
        resource=spec.handle_type,
        reason=handle.session,
        sentence=closed_resource_sentence(
            spec.handle_type, handle.session, call=method_name
        ),
    )


class HandleToolMeta(ABCMeta):
    """Bind one nested HandleTool declaration to its owning handle value."""

    @overload
    def __get__(
        cls,
        obj: None,
        _objtype: type[BaseHandle] | None = None,
    ) -> type[HandleTool]: ...

    @overload
    def __get__(
        cls,
        obj: BaseHandle,
        _objtype: type[BaseHandle] | None = None,
    ) -> Callable[..., Awaitable[object]]: ...

    def __get__(
        cls,
        obj: BaseHandle | None,
        _objtype: type[BaseHandle] | None = None,
    ) -> type[HandleTool] | Callable[..., Awaitable[object]]:
        if obj is None:
            return cls
        _require_snapshot_declares_method(obj, cls.__name__)
        tool_instance: HandleTool = object.__new__(cls)
        tool_instance._handle = obj
        method_contract = _method_spec(type(obj), cls.__name__)

        async def _dispatch(*args: object, **kwargs: object) -> object:
            require_dispatchable_handle(obj, cls.__name__)
            already_ended = ends_an_ended_session(obj, cls.__name__)
            bound_call: Callable[..., Awaitable[object]] = (
                _already_ended
                if already_ended
                else object.__getattribute__(tool_instance, "__call__")
            )
            ctx = get_sandbox_ctx_optional()
            if ctx is None:
                return returned_value(await bound_call(*args, **kwargs))
            method_fn = (
                bound_call
                if already_ended
                else _registered_or_declared_call(
                    handle=obj,
                    method_cls=cls,
                    ctx=ctx,
                    declared_call=bound_call,
                )
            )
            return await get_tool_invoker()(
                ctx,
                tool_name=handle_tool_result_name(obj, cls.__name__),
                signature=method_contract.signature,
                description=method_contract.description,
                contract_payload={
                    "effect": method_contract.effect.value,
                    "handle_type": method_contract.return_handle_type,
                    "method_name": cls.__name__,
                    "return_kind": method_contract.return_kind.value,
                    "result_emission": method_contract.result_emission.value,
                    "gist": (
                        ""
                        if method_contract.gist is None
                        else method_contract.gist.value
                    ),
                },
                fn=method_fn,
                call_args=args,
                call_kwargs=kwargs,
                # The name man() documents this method under, which a refusal
                # points the Agent to.
                doc_name=f"{type(obj).__name__}.{cls.__name__}",
                released_names=_released_names(obj, cls.__name__),
            )

        def _bound(*args: object, **kwargs: object) -> Awaitable[object]:
            return submitting_or_awaitable(
                lambda: _dispatch(*args, **kwargs),
                return_kind=method_contract.return_kind.value,
                signature=method_contract.signature,
                handle_type=method_contract.return_handle_type,
            )

        _bound.__name__ = cls.__name__
        _bound.__qualname__ = f"{type(obj).__name__}.{cls.__name__}"
        _bound.__doc__ = method_contract.description
        return _bound


def _released_names(handle: BaseHandle, method_name: str) -> tuple[str, ...]:
    released = _handle_spec(type(handle)).released_as.get(method_name, ())
    identity = handle.identity_data()
    return tuple(call.name for call in released if call.applies(identity))


def _registered_or_declared_call(
    *,
    handle: BaseHandle,
    method_cls: type[object],
    ctx: ISandboxCtx,
    declared_call: Callable[..., Awaitable[object]],
) -> Callable[..., Awaitable[object]]:
    contract = _method_spec(type(handle), method_cls.__name__)
    builder = getattr(method_cls, "build_handle_method_data", None)
    validator = getattr(method_cls, "validate_handle_method_result", None)
    finalizer = getattr(method_cls, "finalize_handle_method_result", None)
    has_static_route = any(
        callable(candidate) for candidate in (builder, validator, finalizer)
    )
    if not has_static_route:
        return declared_call
    if contract.executor_kind is not HandleMethodExecutorKind.KERNEL_CALL:
        raise RuntimeError(
            "static handle route requires KERNEL_CALL; "
            f"handle={type(handle).__name__} method={method_cls.__name__}"
        )

    async def _invoke(*args: object, **kwargs: object) -> object:
        signature = inspect.signature(method_cls.__call__)
        bound = signature.bind_partial(None, *args, **kwargs)
        parsed_args: JsonObject = {
            str(name): value
            for name, value in bound.arguments.items()
            if name != "self"
        }
        payload_or_awaitable = (
            builder(handle, parsed_args)
            if callable(builder)
            else {**handle.identity_data(), **parsed_args}
        )
        payload = (
            await payload_or_awaitable
            if inspect.isawaitable(payload_or_awaitable)
            else payload_or_awaitable
        )
        validated_payload = validate_json_object_projection(
            payload,
            location=(
                f"HandleTool[{type(handle).__name__}.{method_cls.__name__}].payload"
            ),
        )
        if len(contract.kernel_ops) != 1:
            raise RuntimeError(
                "static handle route requires exactly one kernel operation; "
                f"handle={type(handle).__name__} method={method_cls.__name__} "
                f"kernel_ops={sorted(contract.kernel_ops)!r}"
            )
        operation = next(iter(contract.kernel_ops))
        result = await ctx.sys_call(operation, validated_payload)
        validated_result = validator(result) if callable(validator) else result
        return (
            finalizer(handle, validated_result)
            if callable(finalizer)
            else validated_result
        )

    return _invoke


class HandleTool(Tool, metaclass=HandleToolMeta):
    _handle: BaseHandle

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class BaseHandle(BaseModel):
    """Mutable agent-visible handle with contract-declared durable identity."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    contract: ClassVar[HandleSpec]
    native_method_signatures: ClassVar[Mapping[str, str]] = {}
    __perdura_builtin_handle__: ClassVar[bool]

    reference: ReferenceState = Field(default=ReferenceState.PRESENT, exclude=True)
    consumed: bool = Field(default=False, exclude=True)

    _result_owner_context_id: ContextId | None = PrivateAttr(default=None)
    _result_owner_run_id: RunId | None = PrivateAttr(default=None)
    _result_source_operation_id: OperationId | None = PrivateAttr(default=None)

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: object) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        spec = cls.__dict__.get("contract")
        if not isinstance(spec, HandleSpec):
            return
        location = f"{cls.__module__}.{cls.__qualname__}"
        for field_name in spec.identity_fields:
            field = cls.model_fields.get(field_name)
            if field is None:
                raise ValueError(
                    "HandleSpec.identity_fields names a field the handle model "
                    f"does not declare; location={location} "
                    f"handle_type={spec.handle_type!r} field={field_name!r} "
                    f"declared_fields={sorted(cls.model_fields)!r}"
                )
            if field.frozen is True:
                continue
            raise ValueError(
                "HandleSpec.identity_fields requires Field(frozen=True) on every "
                f"named field; location={location} "
                f"handle_type={spec.handle_type!r} field={field_name!r} "
                f"expected_frozen=True actual_frozen={field.frozen!r}; "
                "identity is the minimal immutable name by which the owning "
                "authority can be asked about this object, so content, "
                "configuration, and mutable state cannot be declared as identity"
            )
        if (
            spec.result_reader() is not None
            and hasattr(cls, "get")
            and not issubclass(cls, Awaitable)
        ):
            cls.contract = spec.read_by_get()

    async def read_current(self) -> bool | None:
        """Refresh this Handle's state fields from the authority that owns it.

        Return whether that authority answered, or None for a Handle type no
        authority answers for, whose own fields are its state.
        """

        return None

    class state(HandleTool):
        async def __call__(self) -> JsonObject:
            current = await self._handle.read_current()
            observation = project_local_handle_state(self._handle)
            operation: JsonObject = {}
            operation_id = observation.identity.get("operation_id")
            ctx = get_sandbox_ctx_optional()
            operation_backed = (
                isinstance(operation_id, str)
                and bool(operation_id)
                and isinstance(self._handle, ResultCapability)
                and _handle_spec(type(self._handle)).result_reader() is not None
            )
            if (
                operation_backed
                and isinstance(operation_id, str)
                and ctx is not None
                and ctx.run_id is None
            ):
                operation = validate_json_object_projection(
                    await ctx.sys_call(
                        OperationOperation.STATE_READ.value,
                        operation_target_arguments(
                            self._handle, operation_id=operation_id
                        ),
                    ),
                    location="BaseHandle.state.operation",
                )
                current = True
            elif operation_backed and current is None:
                current = False
            return {
                "reference": observation.reference.value,
                **(
                    {"session": observation.session.value}
                    if observation.session
                    else {}
                ),
                **observation.details,
                **operation,
                # Said only when the authority that owns the object could not
                # answer here, so the fields are the ones this Handle last
                # received.
                **({"current": False} if current is False else {}),
            }

    def __hash__(self) -> int:
        # asyncio.gather and asyncio.wait key their awaitables in a dict or a
        # set. Identity fields are frozen, so the hash holds while the state
        # fields change, and equal Handles name the same object.
        spec = getattr(type(self), "contract", None)
        fields = spec.identity_fields if isinstance(spec, HandleSpec) else ()
        return hash((type(self), *(repr(getattr(self, field)) for field in fields)))

    def identity_data(self) -> dict[str, object]:
        fields = _handle_spec(type(self)).identity_fields
        dumped = self.model_dump()
        return {field: dumped[field] for field in fields if field in dumped}

    def tool_result_data(self) -> dict[str, object]:
        return {
            **self.serialize(),
            "handle_type": type(self).__name__,
            "handle_states": handle_states(self).projection(),
        }

    def __repr__(self) -> str:
        return f"<{type(self).__name__} handle>"

    def __str__(self) -> str:
        return repr(self)

    async def release(self) -> None:
        """Let go of this reference locally, without asserting anything about it.

        Releasing is the holder's act, not the referent's: whatever the object
        is doing, it keeps doing after the name stops being used.
        """

        self.consumed = True

    async def __aenter__(self) -> BaseHandle:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: object | None,
    ) -> None:
        await self.release()

    def serialize(self) -> dict[str, object]:
        return {
            "type": type(self).__name__,
            "_is_handle": True,
            **({"consumed": True} if self.consumed else {}),
            **self.identity_data(),
        }


class SessionHandle(BaseHandle):
    """The session capability: a continuously live object this reference ends."""

    session: SessionState = Field(default=SessionState.OPEN, exclude=True)

    _session_live: bool = PrivateAttr(default=False)

    class close(HandleTool):
        async def __call__(self) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, SessionHandle):
                raise TypeError(
                    "SessionHandle.close: expected SessionHandle; "
                    f"handle_type={type(handle).__qualname__!r}"
                )
            close_op = _session_close_op(type(handle))
            if close_op is None:
                raise RuntimeError(
                    "SessionHandle.close: Session capability declares no single "
                    f"kernel close operation; handle_type={type(handle).__qualname__!r}"
                )
            await get_sandbox_ctx().sys_call(close_op, handle.identity_data())
            handle.mark_session_closed()
            return control_status(ControlState.CLOSED)

    def mark_session_live(self) -> None:
        self._session_live = True

    def mark_session_closed(self) -> None:
        self._session_live = False
        self.session = SessionState.CLOSED

    @property
    def session_live(self) -> bool:
        return self._session_live

    def __getstate__(self) -> dict[str, object]:
        state = super().__getstate__()
        private = dict(state.get("__pydantic_private__") or {})
        private["_session_live"] = False
        state["__pydantic_private__"] = private
        return state

    def tool_result_data(self) -> dict[str, object]:
        data = super().tool_result_data()
        data["session_live"] = self._session_live
        return data

    async def release(self) -> None:
        if self._session_live:
            ctx = get_sandbox_ctx_optional()
            close_op = _session_close_op(type(self))
            if close_op is None:
                raise RuntimeError(
                    f"{type(self).__name__} has a live session without a close op"
                )
            if ctx is not None:
                await ctx.sys_call(close_op, self.identity_data())
            self.mark_session_closed()
        await super().release()


class ResultCapability:
    """The result capability: a value this reference will one day yield.

    Declared by every Handle whose ending is awaited or reached through
    ``cancel``. It carries no methods of its own so that a Handle with a
    bespoke ``await`` declares the same lifecycle as one using the shared
    ``AsyncResultMixin``.
    """

    result_state: ResultState = Field(default=ResultState.PENDING, exclude=True)

    @classmethod
    def result_value(cls, committed: object) -> object:
        """The value ``await`` returns for this Handle's committed Operation value.

        The one declaration of how a Handle type reshapes its committed result:
        ``await`` applies it after reading the Operation, and a delivered
        ``handle.ready`` applies it to the same recorded value, so the two
        never state one result in two shapes. A type that does not
        reshape returns the committed value unchanged.
        """

        return committed

    @classmethod
    def result_digest(cls, value: object) -> object:
        """The digest of the awaited value, for a result that declares one.

        A Handle whose result declares ``ToolGist.DIGEST`` defines it, and
        registration refuses such a Handle without one. A Handle whose result
        declares ``ToolGist.VALUE`` defines none.
        """

        raise NotImplementedError(
            f"{cls.__name__}.result_digest: this Handle's result declares no digest"
        )

    @classmethod
    def declares_result_digest(cls) -> bool:
        """Whether this Handle type supplies its own ``result_digest``."""

        return cls.result_digest.__func__ is not ResultCapability.result_digest.__func__

    @classmethod
    def result_gist(cls, value: object) -> object:
        """What the row of a read of ``value`` says: the value, or its digest."""

        if not cls.declares_result_digest():
            return value
        return gist_of(value, cls.result_digest)

    @classmethod
    def result_outcome(cls, value: object) -> object:
        """What a named reader hands back: the value, with its gist when digested."""

        if not cls.declares_result_digest():
            return value
        return digest_outcome(value, cls.result_digest)


def mark_result(handle: BaseHandle, state: ResultState) -> None:
    """Record how the operation behind a result-bearing reference ended."""

    if not isinstance(handle, ResultCapability):
        raise TypeError(
            "abi.tool.handle.mark_result: this Handle declares no result "
            f"capability, so it has no {state.value!r} to report; "
            f"handle_type={type(handle).__qualname__!r} "
            f"identity={handle.identity_data()!r}"
        )
    handle.result_state = state


class CancellableMixin(ResultCapability):
    class cancel(HandleTool):
        async def __call__(self) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, BaseHandle):
                raise TypeError(
                    "CancellableMixin.cancel: expected BaseHandle; "
                    f"handle_type={type(handle).__qualname__!r}"
                )
            method = _method_spec(type(handle), "cancel")
            if (
                method.executor_kind is not HandleMethodExecutorKind.KERNEL_CALL
                or len(method.kernel_ops) != 1
            ):
                raise RuntimeError(
                    "CancellableMixin.cancel: cancel requires exactly one kernel "
                    f"operation; handle_type={type(handle).__qualname__!r} "
                    f"kernel_ops={sorted(method.kernel_ops)!r}"
                )
            operation = next(iter(method.kernel_ops))
            result = await get_sandbox_ctx().sys_call(
                operation,
                handle.identity_data(),
            )
            if not isinstance(result, Mapping):
                raise RuntimeError(
                    "CancellableMixin.cancel: the cancel operation must answer "
                    "with a mapping stating whether it cancelled; "
                    f"operation={operation!r} "
                    f"result_type={type(result).__qualname__!r}"
                )
            cancelled = result.get("cancelled") is True
            status = result.get("status")
            if not cancelled and status != ResultState.CANCELLED.value:
                return control_status(ControlState.ALREADY_ENDED)
            mark_result(handle, ResultState.CANCELLED)
            return control_status(ControlState.CANCELLED)


def _session_close_op(handle_cls: type[BaseHandle]) -> str | None:
    for method in _handle_spec(handle_cls).methods:
        if (
            method.name == "close"
            and method.executor_kind is HandleMethodExecutorKind.KERNEL_CALL
            and len(method.kernel_ops) == 1
        ):
            return next(iter(method.kernel_ops))
    return None


def handle_tool_result_name(handle: BaseHandle, method_name: str) -> str:
    return handle_tool_result_name_for_spec(_handle_spec(type(handle)), method_name)


def handle_tool_result_name_for_spec(spec: HandleSpec, method_name: str) -> str:
    """Compose the one name a handle method is recorded and catalogued under.

    Every caller that needs this name calls here. Three implementations of the
    same composition disagreed on what an absent prefix meant, which is why the
    prefix is now required rather than defaulted.
    """

    if not any(method.name == method_name for method in spec.methods):
        raise KeyError(f"{spec.handle_type}.{method_name} is not declared")
    return f"{spec.visible_prefix}.{method_name}"


def _handle_kind(handle_type: str) -> str:
    suffix = "Handle"
    base = handle_type[: -len(suffix)] if handle_type.endswith(suffix) else handle_type
    first_pass = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", base)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", first_pass).lower()


def _projection_value(
    source: HandleProjectionSource,
    select: HandleProjectionSelect,
    key: str,
    identity: Mapping[str, object],
    details: Mapping[str, object],
) -> object:
    if source is HandleProjectionSource.IDENTITY_ONLY:
        return identity.get(key)
    if source is HandleProjectionSource.DETAILS_ONLY:
        return details.get(key)
    primary, secondary = (
        (identity, details)
        if source is HandleProjectionSource.IDENTITY_THEN_DETAILS
        else (details, identity)
    )
    if select is HandleProjectionSelect.TRUTHY:
        return primary.get(key) or secondary.get(key)
    value = primary.get(key)
    return secondary.get(key) if value is None or value == "" else value


def project_handle_details(
    spec: HandleSpec,
    identity: JsonObject,
    local_details: JsonObject,
) -> JsonObject:
    projection = spec.state.projection
    projected: dict[str, object] = {}
    for field in projection.fields:
        if isinstance(field, HandleScalarProjection):
            value = _projection_value(
                field.source,
                field.select,
                field.resolved_source_key,
                identity,
                local_details,
            )
            if field.select is HandleProjectionSelect.TRUTHY and not value:
                continue
            if field.select is HandleProjectionSelect.PRESENT and value in (None, ""):
                continue
            projected[field.display_key] = (
                clip_cell(value, field.clip)
                if field.clip and isinstance(value, str)
                else value
            )
            continue
        if isinstance(field, HandleBoolProjection):
            value = _projection_value(
                field.source,
                HandleProjectionSelect.TRUTHY,
                field.resolved_source_key,
                identity,
                local_details,
            )
            if isinstance(value, bool):
                projected[field.display_key] = value
            continue
        if isinstance(field, HandleFlagSummaryProjection):
            enabled = [
                label
                for source_key, label in field.flags
                if identity.get(source_key, local_details.get(source_key)) is True
            ]
            if enabled:
                projected[field.display_key] = ",".join(enabled)
            continue
        if isinstance(field, HandleVectorSummaryProjection):
            value = local_details.get(field.source_key)
            if isinstance(value, list) and value:
                head = field.sep.join(str(item) for item in value[: field.head])
                projected[field.display_key] = (
                    clip_cell(head, field.clip) if field.clip else head
                )
                projected[field.count_key] = len(value)
    return validate_json_object_projection(
        projected,
        location="abi.tool.handle.project_local_handle_state.details",
    )


def handle_capabilities(handle_cls: type[BaseHandle]) -> frozenset[HandleCapability]:
    """Return the lifecycles this Handle class declares, and no others."""

    declared = {HandleCapability.REFERENCE}
    if issubclass(handle_cls, SessionHandle):
        declared.add(HandleCapability.SESSION)
    if issubclass(handle_cls, ResultCapability):
        declared.add(HandleCapability.RESULT)
    return frozenset(declared)


def handle_states(handle: BaseHandle) -> HandleStates:
    """Read exactly the states this Handle's declared capabilities carry."""

    return HandleStates(
        reference=handle.reference,
        session=handle.session if isinstance(handle, SessionHandle) else None,
        result=handle.result_state if isinstance(handle, ResultCapability) else None,
    )


def require_declared_states(
    handle_cls: type[BaseHandle],
    states: HandleStates,
    *,
    location: str,
) -> None:
    """Refuse states for a capability this Handle class does not declare."""

    declared = handle_capabilities(handle_cls)
    carried = states.capabilities()
    if carried <= declared:
        return
    raise ValueError(
        f"{location}: states name a capability this Handle does not declare; "
        f"handle={handle_cls.__module__}.{handle_cls.__qualname__} "
        f"declared={sorted(declared)!r} carried={sorted(carried)!r} "
        f"states={states.projection()!r}"
    )


def restore_handle_states(handle: BaseHandle, states: HandleStates) -> None:
    """Apply host-resolved states onto a freshly built Handle."""

    require_declared_states(
        type(handle),
        states,
        location="abi.tool.handle.restore_handle_states",
    )
    handle.reference = states.reference
    if isinstance(handle, SessionHandle) and states.session is not None:
        handle.session = states.session
    if isinstance(handle, ResultCapability) and states.result is not None:
        handle.result_state = states.result


def project_local_handle_state(handle: BaseHandle) -> HandleStateResult:
    spec = _handle_spec(type(handle))
    identity = validate_json_object_projection(
        handle.identity_data(), location="abi.tool.handle.state.identity"
    )
    dumped = validate_json_object_projection(
        handle.model_dump(mode="json"), location="abi.tool.handle.state.model"
    )
    local_details = {
        key: value
        for key, value in dumped.items()
        if key not in frozenset(spec.identity_fields)
    }
    states = handle_states(handle)
    kind = _handle_kind(spec.handle_type)
    platform = identity.get("platform")
    declared_kinds = spec.state.projection.kinds
    if isinstance(platform, str) and platform in declared_kinds:
        kind = platform
    elif declared_kinds and kind not in declared_kinds:
        kind = declared_kinds[0]
    return HandleStateResult(
        kind=kind,
        identity=identity,
        reference=states.reference,
        session=states.session,
        result=states.result,
        summary=handle_state_summary(kind, states),
        details=project_handle_details(spec, identity, local_details),
    )


def operation_target_arguments(handle: BaseHandle, *, operation_id: str) -> JsonObject:
    """Name the exact Operation and any returned Handle owner provenance."""
    request: JsonObject = {"operation_id": operation_id}
    owner_context_id = handle._result_owner_context_id
    owner_run_id = handle._result_owner_run_id
    source_operation_id = handle._result_source_operation_id
    if any(
        value is not None
        for value in (owner_context_id, owner_run_id, source_operation_id)
    ):
        if (
            owner_context_id is None
            or owner_run_id is None
            or source_operation_id is None
        ):
            raise ValueError(
                "Run-returned Handle is missing its exact owner provenance"
            )
        request.update(
            {
                "result_owner_context_id": str(owner_context_id),
                "result_owner_run_id": str(owner_run_id),
                "result_source_operation_id": str(source_operation_id),
            }
        )
    return request


__all__ = [
    "BaseHandle",
    "HandleTool",
    "ResultCapability",
    "SessionHandle",
    "handle_capabilities",
    "handle_states",
    "handle_tool_result_name",
    "handle_tool_result_name_for_spec",
    "operation_target_arguments",
    "require_declared_states",
    "require_dispatchable_handle",
    "restore_handle_states",
]
