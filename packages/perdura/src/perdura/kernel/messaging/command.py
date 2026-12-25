"""Canonical Command and its one immutable definition registry."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import (
    require_closed_frozen_model,
    require_closed_frozen_model_instance,
    require_closed_frozen_model_type,
    revalidate_closed_frozen_model,
)
from perdura.kernel.messaging.command_registry import (
    CommandDefinitionNotFoundError,
    CommandFingerprint,
    CommandRegistryError,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
)
from perdura.primitive.identity_span import (
    IncrementalStateDiverged,
    cross_check_incremental_state,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    SerializeAsAny,
    create_model,
    field_validator,
)

COMMAND_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}")
APPEND_ENVELOPE_FIELDS = frozenset({"message_id", "occurred_at"})


def is_command_fingerprint(value: str) -> bool:
    """Report whether one value has the shape every fingerprint producer emits.

    ``FingerprintProjector.fingerprint`` is the sole producer and always returns a
    SHA-256 hex digest.  Storage boundaries reject anything else, so the rule
    belongs beside the type rather than inside one persistence adapter.
    """

    return COMMAND_FINGERPRINT_PATTERN.fullmatch(value) is not None


@runtime_checkable
class FingerprintProjectionFunction(Protocol):
    """Project validated command data to its declared equality model."""

    def __call__(self, data: BaseModel) -> BaseModel: ...


class _ReducedFingerprintModelBuilder(Protocol):
    def __call__(
        self,
        model_name: str,
        /,
        *,
        __config__: ConfigDict,
        **_field_definitions: tuple[object, object],
    ) -> type[BaseModel]: ...


_create_reduced_fingerprint_model: _ReducedFingerprintModelBuilder = create_model


class FingerprintProjector(BaseModel):
    """Closed declaration of canonical fingerprint input coverage."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    projection_model: type[BaseModel]
    covered_input_fields: tuple[str, ...]
    project: FingerprintProjectionFunction

    @field_validator("projection_model")
    @classmethod
    def _validate_projection_model(
        cls,
        value: type[BaseModel],
    ) -> type[BaseModel]:
        closed = require_closed_frozen_model_type(
            value,
            location="FingerprintProjector.projection_model",
        )
        unordered_fields = _unordered_collection_fields(closed)
        if unordered_fields:
            raise ValueError(
                "FingerprintProjector.projection_model: a fingerprint hashes the "
                "projection's JSON dump, which lists an unordered collection in "
                "hash-seed-dependent order; hold a sorted tuple instead; "
                f"model={closed.__qualname__} fields={unordered_fields!r}"
            )
        return closed

    @field_validator("covered_input_fields")
    @classmethod
    def _validate_covered_input_fields(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        if any(not field.strip() for field in value):
            raise ValueError(
                "FingerprintProjector.covered_input_fields: expected canonical "
                f"field names; fields={value!r}"
            )
        return value

    def project_input(self, data: BaseModel) -> BaseModel:
        """The projection of validated input that the fingerprint hashes.

        The two canonical projections build it from the fields of input the
        registry has just validated, so it is not validated again; any other
        projection is.
        """

        projected = self.project(data)
        if not isinstance(
            self.project, IdentityProjection | _AppendEnvelopeExcludingProjection
        ):
            return revalidate_closed_frozen_model(
                projected,
                model_type=self.projection_model,
                location="FingerprintProjector.project",
            )
        built = require_closed_frozen_model_instance(
            projected,
            model_type=self.projection_model,
            location="FingerprintProjector.project",
        )
        if cross_check_incremental_state():
            _require_projection_equals_revalidated(built, self.projection_model)
        return built


@dataclass(frozen=True)
class IdentityProjection:
    """Fingerprint projection that keeps every input field in identity."""

    model_type: type[BaseModel]

    def __call__(self, data: BaseModel) -> BaseModel:
        return require_closed_frozen_model_instance(
            data,
            model_type=self.model_type,
            location=(
                "messaging.command.identity_projection "
                f"model={self.model_type.__qualname__}"
            ),
        )


@dataclass(frozen=True)
class _AppendEnvelopeExcludingProjection:
    """Project a command input to content fields, excluding append identity."""

    input_model: type[BaseModel]
    projection_model: type[BaseModel]

    def __call__(self, data: BaseModel) -> BaseModel:
        validated_input = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=(
                "messaging.command.append_envelope_excluding_projection "
                f"model={self.input_model.__qualname__}"
            ),
        )
        return self.projection_model.model_construct(
            **{
                field_name: getattr(validated_input, field_name)
                for field_name in self.projection_model.model_fields
            }
        )


def _require_projection_equals_revalidated(
    built: BaseModel,
    projection_model: type[BaseModel],
) -> None:
    """Refuse a projection that validating it afresh would have changed.

    The oracle is what `project_input` returned before it trusted the
    validated input: the projection validated from its field values, then
    revalidated. The fingerprint is a dump of it, so the dumps must agree.
    """

    revalidated = revalidate_closed_frozen_model(
        projection_model.model_validate(dict(built)),
        model_type=projection_model,
        location="FingerprintProjector.project cross-check",
    )
    if revalidated.model_dump(mode="json") != built.model_dump(mode="json"):
        raise IncrementalStateDiverged(
            "FingerprintProjector.project: the projection built from validated "
            "input dumps differently from the one validated afresh; "
            f"model={projection_model.__qualname__}"
        )


_UNORDERED_COLLECTION_SCHEMA_TYPES = frozenset({"set", "frozenset"})


def _unordered_collection_fields(model_type: type[BaseModel]) -> tuple[str, ...]:
    """The field paths at which a model's validated schema holds a set.

    It reads pydantic's core schema, which already resolves annotations,
    nested models and shared definitions into one tree.
    """

    found: set[str] = set()

    def visit(node: object, path: str) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item, path)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") in _UNORDERED_COLLECTION_SCHEMA_TYPES:
            found.add(path)
        for key, child in node.items():
            if key == "fields" and isinstance(child, dict):
                for field_name, field_schema in child.items():
                    visit(field_schema, f"{path}.{field_name}")
            else:
                visit(child, path)

    visit(model_type.__pydantic_core_schema__, model_type.__qualname__)
    return tuple(sorted(found))


def _append_envelope_excluding_projection_model(
    input_model: type[BaseModel],
) -> type[BaseModel]:
    surviving_specs: dict[str, tuple[object, object]] = {
        field_name: (field_info.annotation, field_info)
        for field_name, field_info in input_model.model_fields.items()
        if field_name not in APPEND_ENVELOPE_FIELDS
    }
    if not surviving_specs:
        raise CommandRegistryError(
            "default_fingerprint_projector: command input has no content identity; "
            f"model={input_model.__qualname__}"
        )
    projection_model = _create_reduced_fingerprint_model(
        f"{input_model.__name__}Fingerprint",
        __config__=ConfigDict(frozen=True, extra="forbid"),
        **surviving_specs,
    )
    return require_closed_frozen_model_type(
        projection_model,
        location=(
            "default_fingerprint_projector.projection_model "
            f"input_model={input_model.__qualname__}"
        ),
    )


def default_fingerprint_projector(input_model: type[BaseModel]) -> FingerprintProjector:
    """Create the canonical fingerprint projection for one command input model."""

    validated_input_model = require_closed_frozen_model_type(
        input_model,
        location="default_fingerprint_projector.input_model",
    )
    covered_input_fields = tuple(validated_input_model.model_fields)
    present_envelope_fields = APPEND_ENVELOPE_FIELDS & frozenset(covered_input_fields)
    if not present_envelope_fields:
        return FingerprintProjector(
            projection_model=validated_input_model,
            covered_input_fields=covered_input_fields,
            project=IdentityProjection(validated_input_model),
        )
    projection_model = _append_envelope_excluding_projection_model(
        validated_input_model
    )
    return FingerprintProjector(
        projection_model=projection_model,
        covered_input_fields=covered_input_fields,
        project=_AppendEnvelopeExcludingProjection(
            input_model=validated_input_model,
            projection_model=projection_model,
        ),
    )


class Command(BaseModel):
    """One validated requested state transition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: CommandId
    name: CommandName
    data: SerializeAsAny[BaseModel]

    @field_validator("data", mode="before")
    @classmethod
    def _validate_data(cls, value: object) -> object:
        if not isinstance(value, BaseModel):
            raise ValueError(
                "Command.data: expected a validated Pydantic input model; "
                f"received type={type(value).__module__}.{type(value).__qualname__}"
            )
        return require_closed_frozen_model(value, location="Command.data")


__all__ = [
    "APPEND_ENVELOPE_FIELDS",
    "COMMAND_FINGERPRINT_PATTERN",
    "Command",
    "CommandDefinitionNotFoundError",
    "CommandFingerprint",
    "CommandRegistryError",
    "FingerprintProjectionFunction",
    "FingerprintProjector",
    "IdentityProjection",
    "default_fingerprint_projector",
    "is_command_fingerprint",
]
