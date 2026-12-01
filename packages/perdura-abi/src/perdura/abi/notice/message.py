"""Canonical immutable message contract crossing the Plugin ABI."""

from __future__ import annotations

import weakref
from collections.abc import Callable, Container, Hashable, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum, StrEnum, unique
from pathlib import PurePath
from types import NoneType, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    NamedTuple,
    Protocol,
    TypeGuard,
    Union,
    get_args,
    get_origin,
    runtime_checkable,
)
from uuid import UUID
from weakref import WeakKeyDictionary, WeakSet

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import (
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.identity_span import (
    IdentitySpan,
    IncrementalStateDiverged,
    carried_positions,
    cross_check_incremental_state,
    identity_span,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializeAsAny,
    StringConstraints,
    TypeAdapter,
    field_validator,
)
from pydantic.dataclasses import dataclass


@dataclass(config=ConfigDict(frozen=True, extra="forbid"))
class ExternalProtocolData:
    """Explicit type-boundary marker for one protocol-owned JSON field."""

    protocol: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


@unique
class MessageAuthority(StrEnum):
    """What one mailbox message's content may do, beside its identity and
    provenance.

    Closed by construction: exactly four members, no default. `USER` and
    `EXTERNAL` name inbound content of unequal standing; `RUNTIME` names the
    kernel's own record; `AGENT` names a message from any agent, this Task or another,
    which is never user approval; whether the viewer sent it stays the sender
    endpoint's fact.
    """

    USER = "user"
    EXTERNAL = "external"
    RUNTIME = "runtime"
    AGENT = "agent"


RECORD_AUTHORITIES = frozenset({MessageAuthority.RUNTIME, MessageAuthority.EXTERNAL})
"""The authorities a runtime component or a tool may declare for what it wrote.

`USER` and `AGENT` are the standing of an endpoint's author; only a registered
endpoint resolves to them.
"""


def require_record_authority(value: MessageAuthority) -> MessageAuthority:
    """Refuse a declared record authority that only an endpoint may resolve to."""

    if value not in RECORD_AUTHORITIES:
        raise ValueError(
            "a declared record authority is runtime or external; "
            f"actual={value.value!r}"
        )
    return value


@unique
class MessageSourceKind(StrEnum):
    ENDPOINT = "endpoint"
    RUNTIME = "runtime"


class EndpointMessageSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageSourceKind.ENDPOINT]
    endpoint_id: EndpointId


class RuntimeMessageSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageSourceKind.RUNTIME]
    component_id: RuntimeComponentId
    content_authority: MessageAuthority

    @field_validator("content_authority")
    @classmethod
    def _validate_content_authority(cls, value: MessageAuthority) -> MessageAuthority:
        return require_record_authority(value)


MessageSource = Annotated[
    EndpointMessageSource | RuntimeMessageSource,
    Field(discriminator="kind"),
]


def require_closed_frozen_model(
    model: BaseModel,
    *,
    location: str,
) -> BaseModel:
    model_type = type(model)
    require_closed_frozen_model_type(model_type, location=location)
    return model


def require_closed_frozen_model_instance[ModelT: BaseModel](
    model: BaseModel,
    *,
    model_type: type[ModelT],
    location: str,
) -> ModelT:
    require_closed_frozen_model(model, location=location)
    require_closed_frozen_model_type(model_type, location=location)
    if not _is_exact_model_type(model, model_type):
        raise ValueError(
            f"{location}: expected exact model type; "
            f"expected={model_type.__module__}.{model_type.__qualname__} "
            f"actual={type(model).__module__}.{type(model).__qualname__}"
        )
    return model


def _is_exact_model_type[ModelT: BaseModel](
    model: BaseModel,
    model_type: type[ModelT],
) -> TypeGuard[ModelT]:
    return type(model) is model_type


# Whether a model type is closed and frozen is a property of the type, so the
# annotation walk that decides it runs once per type. Weak keys let a Plugin's
# dynamically defined payload types be collected with the module that defined them.
_CLOSED_FROZEN_MODEL_TYPES: WeakSet[type[BaseModel]] = WeakSet()

# Validation context marking a rehydration of the host's own serialized model
# rather than an inbound wire payload. A model whose field carries a wire alias
# is stored under its Python field name, so only this marker distinguishes
# "the host is reading back what it wrote" from "a caller sent the wrong key".
INTERNAL_REVALIDATION_KEY = "perdura_internal_revalidation"
INTERNAL_REVALIDATION_CONTEXT: dict[str, bool] = {INTERNAL_REVALIDATION_KEY: True}


def is_internal_revalidation(context: object) -> bool:
    """Report whether a validation context marks an internal rehydration."""

    return isinstance(context, dict) and context.get(INTERNAL_REVALIDATION_KEY) is True


def require_closed_frozen_model_type(
    model_type: type[BaseModel],
    *,
    location: str,
) -> type[BaseModel]:
    if model_type in _CLOSED_FROZEN_MODEL_TYPES:
        return model_type
    _require_closed_frozen_model_config(model_type, location=location)
    _require_closed_schema_model(
        model_type,
        location=location,
        active_models=frozenset(),
    )
    _CLOSED_FROZEN_MODEL_TYPES.add(model_type)
    return model_type


def revalidate_closed_frozen_model[ModelT: BaseModel](
    model: BaseModel,
    *,
    model_type: type[ModelT],
    location: str,
) -> ModelT:
    require_closed_frozen_model(model, location=location)
    require_closed_frozen_model_type(model_type, location=location)
    serialized = model.model_dump(
        mode="python",
        round_trip=True,
        warnings="none",
        by_alias=True,
    )
    return model_type.model_validate(
        serialized,
        context=INTERNAL_REVALIDATION_CONTEXT,
    )


def revalidate_replaced_nodes[ModelT: BaseModel](
    candidate: BaseModel,
    *,
    previous: BaseModel | None,
    model_type: type[ModelT],
    location: str,
) -> ModelT:
    """Validate the nodes one command created or replaced, and install those.

    The sibling above re-validates every node of a tree on every call. This one
    validates exactly the nodes that are not the same objects as the previously
    installed tree's counterparts, with the same field validators, model
    validators, scalar and JsonValue checks, and the same closed-and-frozen type
    check on the root and on every new node's type. A node that is the same
    object is trusted: every model in the tree is frozen, and the previous tree
    was itself either fully validated at load or validated this way when it was
    installed.

    A tuple's members are compared with the previous tuple's by identity
    (`identity_span`), so only the members inside the one span where they
    differ are validated. The container holding that tuple decides its own
    invariants over the change, not over every member it holds, when it can:
    a container that declares no validator needs only the type of each
    arriving member checked, and one that declares validators may decide them
    from the change through `IncrementallyAdmittedContainer`. Any other
    container re-runs its validators over its whole contents.

    The returned tree, not the input, is what a caller installs, so a validator
    that normalizes still normalizes.
    """

    require_closed_frozen_model_instance(
        candidate,
        model_type=model_type,
        location=location,
    )
    counterpart = previous if isinstance(previous, model_type) else None
    if cross_check_incremental_state():
        validated = _cross_checked_model_node(candidate, counterpart, location=location)
    else:
        validated = _validated_model_node(
            candidate,
            counterpart,
            location=location,
            incremental=True,
        )
    return require_closed_frozen_model_instance(
        validated,
        model_type=model_type,
        location=location,
    )


@runtime_checkable
class IncrementallyAdmittedContainer(Protocol):
    """A container that decides its own invariants from one change.

    `admit_change` receives the previously installed container, the
    candidate a command built, the candidate's field values after their new
    members were validated, and, for each tuple field whose members changed,
    the span where they did. It returns the container to install, raises
    `ValueError` when the change breaks an invariant, or returns None to have
    every validator run over the whole contents instead. It must refuse
    exactly what those validators would refuse.
    """

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> BaseModel | None: ...


def admit_unique_members[ContainerT: BaseModel, MemberT](
    container_type: type[ContainerT],
    *,
    previous: BaseModel,
    fields: Mapping[str, object],
    spans: Mapping[str, IdentitySpan],
    field: str,
    members: Callable[[ContainerT], tuple[MemberT, ...]],
    key: Callable[[MemberT], Hashable],
    refusal: str,
    held_keys: Callable[[ContainerT], Container[Hashable]] | None = None,
) -> ContainerT | None:
    """Admit one change to a container whose invariant is a unique member key.

    An arriving key is a duplicate when it arrives twice or when the previous
    container holds it at a position the change left in place. The previous
    container's keys come from `held_keys` when the container keeps an index
    of its own, and otherwise from one key-to-position map held beside each
    container and carried to the next by the change, so no member outside the
    span is read.
    """

    span = spans.get(field)
    if span is None or not isinstance(previous, container_type):
        return None
    admitted = container_type.model_construct(set(fields), **fields)
    carried = held_keys is None
    previous_keys = (
        _unique_key_positions(previous, field, members, key)
        if held_keys is None
        else held_keys(previous)
    )
    leaving: dict[Hashable, int] = {
        key(member): position
        for position, member in enumerate(
            members(previous)[span.start : span.previous_stop], start=span.start
        )
    }
    arriving: dict[Hashable, int] = {}
    for position, member in enumerate(
        members(admitted)[span.start : span.resulting_stop], start=span.start
    ):
        member_key = key(member)
        if member_key in arriving or (
            member_key in previous_keys and member_key not in leaving
        ):
            raise ValueError(f"{refusal}; duplicate={member_key!r}")
        arriving[member_key] = position
    if carried:
        _remember_unique_key_positions(
            admitted,
            field,
            carried_positions(
                _unique_key_positions(previous, field, members, key),
                leaving,
                arriving,
            ),
        )
    return admitted


# One key-to-position map per container instance and field, for a container
# that keeps no index of its own. Keyed by identity rather than by the model,
# whose hash would walk every member; the entry dies with its container.
_UNIQUE_KEY_POSITIONS: dict[
    tuple[int, str],
    tuple[weakref.ref[BaseModel], Mapping[Hashable, int]],
] = {}


def _unique_key_positions[ContainerT: BaseModel, MemberT](
    container: ContainerT,
    field: str,
    members: Callable[[ContainerT], tuple[MemberT, ...]],
    key: Callable[[MemberT], Hashable],
) -> Mapping[Hashable, int]:
    entry = _UNIQUE_KEY_POSITIONS.get((id(container), field))
    if entry is not None and entry[0]() is container:
        return entry[1]
    positions: dict[Hashable, int] = {
        key(member): position for position, member in enumerate(members(container))
    }
    _remember_unique_key_positions(container, field, positions)
    return positions


def _remember_unique_key_positions(
    container: BaseModel,
    field: str,
    positions: Mapping[Hashable, int],
) -> None:
    entry_key = (id(container), field)

    def _forget(_reference: weakref.ref[BaseModel]) -> None:
        _UNIQUE_KEY_POSITIONS.pop(entry_key, None)

    _UNIQUE_KEY_POSITIONS[entry_key] = (weakref.ref(container, _forget), positions)


def _cross_checked_model_node[NodeT: BaseModel](
    candidate: NodeT,
    counterpart: BaseModel | None,
    *,
    location: str,
) -> NodeT:
    """Validate incrementally, and refuse unless full validation agrees."""

    try:
        incremental = _validated_model_node(
            candidate,
            counterpart,
            location=location,
            incremental=True,
        )
    except ValueError as refusal:
        try:
            _validated_model_node(
                candidate,
                counterpart,
                location=location,
                incremental=False,
            )
        except ValueError:
            raise refusal from None
        raise IncrementalStateDiverged(
            f"{location}: incremental validation refused a state the full "
            f"container validators accept; reason={refusal}"
        ) from refusal
    try:
        full = _validated_model_node(
            candidate,
            counterpart,
            location=location,
            incremental=False,
        )
    except ValueError as error:
        raise IncrementalStateDiverged(
            f"{location}: incremental validation admitted a state the full "
            f"container validators refuse; reason={error}"
        ) from error
    if full != incremental:
        raise IncrementalStateDiverged(
            f"{location}: incremental validation installed a state that differs "
            "from the one the full container validators install"
        )
    return incremental


# The fields whose annotation can carry a model are a property of the type, so
# the annotation walk that finds them runs once per type. Weak keys let a
# Plugin's dynamically defined payload types be collected with their module.
_MODEL_BEARING_FIELDS: WeakKeyDictionary[type[BaseModel], tuple[str, ...]] = (
    WeakKeyDictionary()
)


def _validated_model_node[NodeT: BaseModel](
    candidate: NodeT,
    previous: BaseModel | None,
    *,
    location: str,
    incremental: bool,
) -> NodeT:
    if candidate is previous:
        return candidate
    node_type = type(candidate)
    require_closed_frozen_model_type(node_type, location=location)
    counterpart = previous if type(previous) is node_type else None
    replaced: dict[str, object] = {}
    spans: dict[str, IdentitySpan] = {}
    for field_name in _model_bearing_fields(node_type):
        value = getattr(candidate, field_name)
        prior = None if counterpart is None else getattr(counterpart, field_name)
        if value is prior:
            continue
        field_location = f"{location}.{field_name}"
        if isinstance(value, tuple):
            rebuilt, span = _validated_tuple(
                value,
                prior if isinstance(prior, tuple) else (),
                location=field_location,
                incremental=incremental,
            )
            replaced[field_name] = rebuilt
            if span is not None:
                spans[field_name] = span
            continue
        replaced[field_name] = _validated_field_value(
            value,
            prior,
            location=field_location,
            incremental=incremental,
        )
    fields = {
        field_name: getattr(candidate, field_name)
        for field_name in node_type.model_fields
    }
    fields.update(replaced)
    if incremental and counterpart is not None:
        admitted = _admitted_change(
            node_type, counterpart, candidate, fields, spans, location=location
        )
        if admitted is not None:
            return admitted
    return node_type.model_validate(fields, context=INTERNAL_REVALIDATION_CONTEXT)


def _validated_tuple(
    value: tuple[object, ...],
    prior: tuple[object, ...],
    *,
    location: str,
    incremental: bool,
) -> tuple[tuple[object, ...], IdentitySpan | None]:
    """Validate the members inside the changed span, keeping every other one.

    A member replaced in place is validated against the member it replaced,
    so its own unchanged nodes stay trusted. A member that is the same object
    as one the span held, moved by an insertion or a removal before it, is
    that trusted member. A tuple holding the same objects as the previous
    one is the previous one.
    """

    span = identity_span(prior, value)
    if span is None:
        return prior, None
    held = {id(member): member for member in prior[span.start : span.previous_stop]}
    arriving = value[span.start : span.resulting_stop]
    validated = tuple(
        item
        if held.get(id(item)) is item
        else _validated_field_value(
            item,
            prior[position] if position < span.previous_stop else None,
            location=f"{location}[{position}]",
            incremental=incremental,
        )
        for position, item in enumerate(arriving, start=span.start)
    )
    if all(checked is item for checked, item in zip(validated, arriving, strict=True)):
        return value, span
    return (
        (*value[: span.start], *validated, *value[span.resulting_stop :]),
        span,
    )


def _validated_field_value(
    value: object,
    prior: object,
    *,
    location: str,
    incremental: bool,
) -> object:
    if isinstance(value, BaseModel):
        return _validated_model_node(
            value,
            prior if isinstance(prior, BaseModel) else None,
            location=location,
            incremental=incremental,
        )
    if isinstance(value, tuple):
        rebuilt, _span = _validated_tuple(
            value,
            prior if isinstance(prior, tuple) else (),
            location=location,
            incremental=incremental,
        )
        return rebuilt
    if isinstance(value, list):
        retained = _identities(prior)
        return [
            item
            if id(item) in retained
            else _validated_field_value(
                item,
                None,
                location=f"{location}[{index}]",
                incremental=incremental,
            )
            for index, item in enumerate(value)
        ]
    if isinstance(value, (frozenset, set)):
        retained = _identities(prior)
        rebuilt_members = [
            item
            if id(item) in retained
            else _validated_field_value(
                item,
                None,
                location=f"{location}{{}}",
                incremental=incremental,
            )
            for item in value
        ]
        return (
            frozenset(rebuilt_members)
            if isinstance(value, frozenset)
            else set(rebuilt_members)
        )
    if isinstance(value, dict):
        retained = _identities(prior.values() if isinstance(prior, dict) else None)
        return {
            key: (
                item
                if id(item) in retained
                else _validated_field_value(
                    item,
                    None,
                    location=f"{location}[{key!r}]",
                    incremental=incremental,
                )
            )
            for key, item in value.items()
        }
    return value


def _admitted_change[NodeT: BaseModel](
    node_type: type[NodeT],
    previous: BaseModel,
    candidate: NodeT,
    fields: dict[str, object],
    spans: dict[str, IdentitySpan],
    *,
    location: str,
) -> NodeT | None:
    """The container installed from one change, or None to validate it whole.

    Every changed model value was validated above as its own type, and every
    arriving tuple member too, so what the container's own schema still checks
    about them is only that each type is one its field admits. Any other
    changed field is validated alone against its own annotation. Whatever the
    container's validators decide belongs to the container itself, through
    `IncrementallyAdmittedContainer`; `model_validate` would instead re-run the
    validators of every child model it holds, changed or not.
    """

    admission = _incremental_admission(node_type)
    if admission is None:
        return None
    for field_name, value in tuple(fields.items()):
        if value is getattr(previous, field_name):
            continue
        member_types = admission.member_types.get(field_name)
        model_types = admission.model_types.get(field_name)
        span = spans.get(field_name)
        if member_types is not None and span is not None and isinstance(value, tuple):
            if not all(
                isinstance(member, member_types)
                for member in value[span.start : span.resulting_stop]
            ):
                return None
        elif model_types is not None and isinstance(value, BaseModel):
            if not isinstance(value, model_types):
                return None
        else:
            adapter = _field_adapter(node_type, field_name)
            if adapter is None:
                return None
            try:
                fields[field_name] = adapter.validate_python(
                    value, context=INTERNAL_REVALIDATION_CONTEXT
                )
            except ValueError as error:
                raise ValueError(
                    f"{location}.{field_name}: {node_type.__qualname__}."
                    f"{field_name} does not validate; reason={error}"
                ) from error
    if not admission.has_validators:
        return node_type.model_construct(set(fields), **fields)
    if not isinstance(node_type, IncrementallyAdmittedContainer):
        return None
    admitted = node_type.admit_change(
        previous=previous,
        candidate=candidate,
        fields=fields,
        spans=spans,
    )
    if admitted is None:
        return None
    if isinstance(admitted, node_type) and type(admitted) is node_type:
        return admitted
    raise TypeError(
        "revalidate_replaced_nodes: admit_change returned another type; "
        f"expected={node_type.__qualname__} actual={type(admitted).__qualname__}"
    )


class _IncrementalAdmission(NamedTuple):
    """What a container type's schema checks about a change to its fields."""

    member_types: dict[str, tuple[type[BaseModel], ...]]
    model_types: dict[str, tuple[type[BaseModel], ...]]
    has_validators: bool


_INCREMENTAL_ADMISSIONS: WeakKeyDictionary[
    type[BaseModel], _IncrementalAdmission | None
] = WeakKeyDictionary()


def _incremental_admission(
    model_type: type[BaseModel],
) -> _IncrementalAdmission | None:
    if model_type in _INCREMENTAL_ADMISSIONS:
        return _INCREMENTAL_ADMISSIONS[model_type]
    member_types: dict[str, tuple[type[BaseModel], ...]] = {}
    model_types: dict[str, tuple[type[BaseModel], ...]] = {}
    for field_name, field in model_type.model_fields.items():
        if field.metadata:
            continue
        tuple_members = _tuple_member_model_types(field.annotation)
        if tuple_members is not None:
            member_types[field_name] = tuple_members
        field_models = _field_model_types(field.annotation)
        if field_models is not None:
            model_types[field_name] = field_models
    decorators = model_type.__pydantic_decorators__
    admission = (
        None
        if model_type.__pydantic_root_model__
        else _IncrementalAdmission(
            member_types=member_types,
            model_types=model_types,
            has_validators=bool(
                decorators.validators
                or decorators.field_validators
                or decorators.root_validators
                or decorators.model_validators
            )
            or model_type.model_post_init is not BaseModel.model_post_init,
        )
    )
    _INCREMENTAL_ADMISSIONS[model_type] = admission
    return admission


def _field_model_types(annotation: object) -> tuple[type[BaseModel], ...] | None:
    """The model types a field admits, when it admits models and nothing else.

    `None` in an optional field is not a model; a changed value of `None`
    is validated against the whole annotation instead.
    """

    members = (
        get_args(annotation)
        if get_origin(annotation) in {Union, UnionType}
        else (annotation,)
    )
    models = tuple(
        member
        for member in members
        if isinstance(member, type) and issubclass(member, BaseModel)
    )
    if not models or any(
        member not in models and member is not NoneType for member in members
    ):
        return None
    return models


# Model configuration that changes how one field's value validates. A field of
# a model that sets any of these is left to the model's own validation, so a
# field validated alone always sees exactly the settings the model applies.
_FIELD_VALIDATION_CONFIG_KEYS = frozenset(
    {
        "strict",
        "arbitrary_types_allowed",
        "str_strip_whitespace",
        "str_to_lower",
        "str_to_upper",
        "str_min_length",
        "str_max_length",
        "allow_inf_nan",
        "coerce_numbers_to_str",
        "use_enum_values",
        "regex_engine",
        "val_json_bytes",
        "validate_default",
    }
)

_FIELD_ADAPTERS: WeakKeyDictionary[
    type[BaseModel], dict[str, TypeAdapter[object] | None]
] = WeakKeyDictionary()


def _field_adapter(
    model_type: type[BaseModel],
    field_name: str,
) -> TypeAdapter[object] | None:
    """A validator for one field of a model, or None when it cannot stand alone.

    A field with a discriminator, or of a model whose configuration changes
    how a field validates, is left to the model's own validation.
    """

    adapters = _FIELD_ADAPTERS.setdefault(model_type, {})
    if field_name in adapters:
        return adapters[field_name]
    field = model_type.model_fields[field_name]
    adapter: TypeAdapter[object] | None = None
    if field.discriminator is None and _FIELD_VALIDATION_CONFIG_KEYS.isdisjoint(
        model_type.model_config
    ):
        annotation = (
            Annotated[(field.annotation, *field.metadata)]
            if field.metadata
            else field.annotation
        )
        adapter = TypeAdapter(annotation)
    adapters[field_name] = adapter
    return adapter


def _tuple_member_model_types(
    annotation: object,
) -> tuple[type[BaseModel], ...] | None:
    """The model types a `tuple[M, ...]` annotation admits, when that is all."""

    if get_origin(annotation) is not tuple:
        return None
    arguments = get_args(annotation)
    if len(arguments) != 2 or arguments[1] is not Ellipsis:
        return None
    member = arguments[0]
    members = (
        get_args(member) if get_origin(member) in {Union, UnionType} else (member,)
    )
    if not all(
        isinstance(candidate, type) and issubclass(candidate, BaseModel)
        for candidate in members
    ):
        return None
    return tuple(members)


def _identities(prior: object) -> frozenset[int]:
    """The identities of `prior`'s members, which stay alive for this walk.

    The previously installed tree is held by the caller for the whole call, so
    no member can be collected and no identity can be reused by a new object
    while this set is consulted.
    """

    if isinstance(prior, (tuple, list, frozenset, set)):
        return frozenset(id(item) for item in prior)
    if isinstance(prior, dict):
        return frozenset(id(item) for item in prior.values())
    return frozenset()


def _model_bearing_fields(model_type: type[BaseModel]) -> tuple[str, ...]:
    cached = _MODEL_BEARING_FIELDS.get(model_type)
    if cached is not None:
        return cached
    fields = tuple(
        field_name
        for field_name, field in model_type.model_fields.items()
        if _annotation_carries_a_model(field.annotation)
    )
    _MODEL_BEARING_FIELDS[model_type] = fields
    return fields


def _annotation_carries_a_model(annotation: object) -> bool:
    if isinstance(annotation, type):
        return issubclass(annotation, BaseModel)
    supertype = getattr(annotation, "__supertype__", None)
    if supertype is not None:
        return _annotation_carries_a_model(supertype)
    return any(
        _annotation_carries_a_model(argument)
        for argument in get_args(annotation)
        if argument is not Ellipsis
    )


def _require_closed_frozen_model_config(
    model_type: type[BaseModel],
    *,
    location: str,
) -> None:
    if model_type.model_config.get("frozen") is not True:
        raise ValueError(
            f"{location}: schema closure expected a frozen Pydantic model; "
            f"model={model_type.__module__}.{model_type.__qualname__}"
        )
    if model_type.model_config.get("extra") != "forbid" and not (
        model_type.model_config.get("extra") == "ignore"
        and getattr(model_type, "perdura_open_envelope", False) is True
    ):
        raise ValueError(
            f"{location}: schema closure expected extra='forbid'; "
            f"model={model_type.__module__}.{model_type.__qualname__} "
            f"extra={model_type.model_config.get('extra')!r}"
        )


def _require_closed_schema_model(
    model_type: type[BaseModel],
    *,
    location: str,
    active_models: frozenset[type[BaseModel]],
) -> None:
    if model_type in active_models:
        raise ValueError(
            f"{location}: schema closure rejects recursive Pydantic models; "
            f"model={model_type.__module__}.{model_type.__qualname__}"
        )
    nested_active_models = active_models | {model_type}
    for field_name, field in model_type.model_fields.items():
        field_location = f"{location}.{field_name}"
        protocol_markers = tuple(
            metadata
            for metadata in field.metadata
            if isinstance(metadata, ExternalProtocolData)
        )
        if protocol_markers:
            if len(protocol_markers) != 1 or not _is_external_protocol_json_annotation(
                field.annotation
            ):
                raise ValueError(
                    f"{field_location}: schema closure permits ExternalProtocolData "
                    "only once on an exact pydantic.JsonValue field or "
                    "JsonValue | None; "
                    f"annotation={field.annotation!r} markers={protocol_markers!r}"
                )
            continue
        _require_closed_schema_annotation(
            field.annotation,
            location=field_location,
            active_models=nested_active_models,
        )


def _is_external_protocol_json_annotation(annotation: object) -> bool:
    if annotation is JsonValue:
        return True
    origin = get_origin(annotation)
    if origin in {Union, UnionType}:
        return set(get_args(annotation)) == {JsonValue, NoneType}
    return False


def _require_closed_schema_annotation(
    annotation: object,
    *,
    location: str,
    active_models: frozenset[type[BaseModel]],
) -> None:
    # Type-boundary rationale: Any is inspected as a schema token here; no unvalidated value crosses ABI.
    if annotation is Any or annotation is object:
        raise ValueError(
            f"{location}: schema closure rejects Any and object; annotation={annotation!r}"
        )
    if annotation is JsonValue:
        raise ValueError(
            f"{location}: schema closure rejects open JSON without an explicit "
            "ExternalProtocolData marker"
        )
    supertype = getattr(annotation, "__supertype__", None)
    if supertype is not None:
        _require_closed_schema_annotation(
            supertype,
            location=location,
            active_models=active_models,
        )
        return
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is Annotated:
        _require_closed_schema_annotation(
            arguments[0], location=location, active_models=active_models
        )
        return
    if origin in {Union, UnionType}:
        for member in arguments:
            _require_closed_schema_annotation(
                member, location=location, active_models=active_models
            )
        return
    if origin is Literal:
        if not all(isinstance(member, Enum) for member in arguments):
            raise ValueError(
                f"{location}: schema closure permits Literal only for Enum members; "
                f"members={arguments!r}"
            )
        return
    if origin in {list, set, dict}:
        raise ValueError(
            f"{location}: schema closure rejects mutable or open containers; "
            f"annotation={annotation!r}"
        )
    if origin in {tuple, frozenset}:
        for member in arguments:
            if member is Ellipsis:
                continue
            _require_closed_schema_annotation(
                member, location=location, active_models=active_models
            )
        return
    scalar_types = {
        NoneType,
        bool,
        bytes,
        date,
        datetime,
        Decimal,
        float,
        int,
        str,
        time,
        timedelta,
        UUID,
    }
    if annotation in scalar_types:
        return
    if isinstance(annotation, type) and issubclass(annotation, PurePath):
        raise ValueError(
            f"{location}: schema closure rejects host Path capabilities; "
            f"annotation={annotation.__module__}.{annotation.__qualname__}"
        )
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        _require_closed_frozen_model_config(annotation, location=location)
        _require_closed_schema_model(
            annotation,
            location=location,
            active_models=active_models,
        )
        return
    raise ValueError(
        f"{location}: schema closure rejects an unsupported annotation; "
        f"annotation={annotation!r}"
    )


class MessageMeta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: MessageId
    name: MessageName
    source: MessageSource
    at: OccurredAt
    reply_to: MessageId | None = None
    caused_by: MessageId | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: MessageName) -> MessageName:
        parsed = parse_message_name(value)
        if parsed != value:
            raise ValueError(
                "MessageMeta.name: expected a canonical MessageName; "
                f"received name={value!r} canonical={parsed!r}"
            )
        return value


class Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    meta: MessageMeta
    data: SerializeAsAny[BaseModel]

    @field_validator("data", mode="before")
    @classmethod
    def _validate_payload_boundary(cls, value: object) -> object:
        if not isinstance(value, BaseModel):
            raise ValueError(
                "Message.data: expected a validated Pydantic payload model; "
                f"received type={type(value).__module__}.{type(value).__qualname__}"
            )
        return require_closed_frozen_model(value, location="Message.data")


__all__ = [
    "INTERNAL_REVALIDATION_CONTEXT",
    "INTERNAL_REVALIDATION_KEY",
    "RECORD_AUTHORITIES",
    "EndpointMessageSource",
    "ExternalProtocolData",
    "IncrementallyAdmittedContainer",
    "Message",
    "MessageAuthority",
    "MessageMeta",
    "MessageSource",
    "MessageSourceKind",
    "RuntimeMessageSource",
    "admit_unique_members",
    "is_internal_revalidation",
    "require_closed_frozen_model",
    "require_closed_frozen_model_instance",
    "require_closed_frozen_model_type",
    "require_record_authority",
    "revalidate_closed_frozen_model",
    "revalidate_replaced_nodes",
]
