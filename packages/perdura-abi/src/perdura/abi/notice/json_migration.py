"""Baseline-to-current JSON payload migration shared by every durable owner.

This is the one migration mechanism for every owner-local JSON contract that
stores its own version: partitions (`perdura.kernel...actor_state_partitions`),
archive/namespace/secret documents, and now core `MessageDefinition` payloads
(`perdura.abi.notice.message_definition`). It lives in `perdura-abi` because the
canonical Message ABI itself needs it; `perdura.kernel` re-exports nothing of its
own for it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from enum import Enum, unique
from typing import Self

from perdura.abi.json import JsonObject, is_string_object_dict
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict, TypeAdapter, model_validator

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
type JsonObjectMigration = Callable[[JsonObject], JsonObject]
type JsonObjectLossDescription = Callable[[JsonObject], tuple[str, ...]]


@unique
class SequenceWalk(Enum):
    """The one non-key path segment: descend into every element of a list."""

    EACH_ELEMENT = "each_element"


type JsonFieldPath = tuple[str | SequenceWalk, ...]
"""One stored field, named from the payload root: keys, `EACH_ELEMENT`, key.

`("history", "raw_tail", SequenceWalk.EACH_ELEMENT, "tool_calls")` names the
`tool_calls` field of every entry in `history.raw_tail`. The last segment is
always the field's own key, which is what makes a path removable.
"""


class JsonMigrationStep(BaseModel):
    """One pure adjacent migration for an owner-local JSON contract.

    `removes` and `introduces` carry no default. A version bump that adds a
    field and does not say so leaves a fixture producer free to freeze that
    field into bytes no older build ever wrote, and the upgrade under test
    then never has to supply it -- which is how a required field reached an
    installed instance through a green compatibility suite.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    from_version: SchemaVersion
    to_version: SchemaVersion
    # Fields the source version stored and the target version does not. The
    # chain removes them after `migrate` runs, so a rename still reads its old
    # field; a step that removes and nothing else needs no `migrate` at all.
    removes: frozenset[JsonFieldPath]
    # Fields the target version stores and the source version could not have.
    introduces: frozenset[JsonFieldPath]
    migrate: JsonObjectMigration | None = None
    describe_loss: JsonObjectLossDescription | None = None

    @model_validator(mode="after")
    def _require_adjacent_versions(self) -> Self:
        if int(self.to_version) != int(self.from_version) + 1:
            raise ValueError(
                "JsonMigrationStep: migration must be adjacent; "
                f"from_version={self.from_version!r} to_version={self.to_version!r}"
            )
        if not self.removes and self.migrate is None:
            raise ValueError(
                "JsonMigrationStep: a step must remove a declared field or carry a "
                f"migration; from_version={self.from_version!r}"
            )
        overlapping = self.removes & self.introduces
        if overlapping:
            raise ValueError(
                "JsonMigrationStep: a field cannot be both removed and introduced; "
                f"from_version={self.from_version!r} paths={sorted(map(str, overlapping))!r}"
            )
        return self

    def losses(self, source: JsonObject) -> tuple[str, ...]:
        """Describe what this step cannot carry forward from one source payload."""

        if self.describe_loss is None:
            return ()
        return self.describe_loss(source)

    def apply(self, payload: JsonObject) -> JsonObject:
        """Migrate one payload, then drop every field this step declares gone."""

        migrated = payload if self.migrate is None else self.migrate(payload)
        if not self.removes:
            return migrated
        return without_field_paths(
            migrated,
            self.removes,
            location=(
                f"json migration step {int(self.from_version)} to "
                f"{int(self.to_version)}"
            ),
        )


class JsonMigrationOutcome(BaseModel):
    """One migrated payload and every value the chain could not carry forward."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: JsonObject
    losses: tuple[str, ...] = ()


class JsonMigrationChain(BaseModel):
    """One complete baseline-to-current migration chain for a JSON owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: str
    version_field: str | None = "schema_version"
    baseline: SchemaVersion
    current: SchemaVersion
    steps: tuple[JsonMigrationStep, ...] = ()

    @model_validator(mode="after")
    def _require_contiguous_chain(self) -> Self:
        expected_count = int(self.current) - int(self.baseline)
        if not self.owner.strip():
            raise ValueError("JsonMigrationChain.owner: expected non-empty text")
        if self.version_field is not None and not self.version_field.strip():
            raise ValueError(
                "JsonMigrationChain.version_field: expected non-empty text or None"
            )
        if expected_count < 0 or len(self.steps) != expected_count:
            raise ValueError(
                "JsonMigrationChain: incomplete baseline-to-current chain; "
                f"owner={self.owner!r} baseline={self.baseline!r} "
                f"current={self.current!r} step_count={len(self.steps)!r} "
                f"expected_count={expected_count!r}"
            )
        for offset, step in enumerate(self.steps):
            expected_from = int(self.baseline) + offset
            if int(step.from_version) != expected_from:
                raise ValueError(
                    "JsonMigrationChain: gap or ordering error; "
                    f"owner={self.owner!r} expected_from={expected_from!r} "
                    f"actual_from={step.from_version!r}"
                )
        return self

    def migrate(self, payload: JsonObject) -> JsonObject:
        """Migrate one payload that carries its own schema version."""

        version_field = self.version_field
        if version_field is None:
            raise ValueError(
                "JsonMigrationChain.migrate: this chain keeps the version outside "
                f"the payload; use migrate_from; owner={self.owner!r}"
            )
        raw_version = payload.get(version_field)
        if not isinstance(raw_version, int) or isinstance(raw_version, bool):
            raise ValueError(
                "JsonMigrationChain.migrate: version field must be an integer; "
                f"owner={self.owner!r} version_field={version_field!r} "
                f"actual={raw_version!r}"
            )
        return self.migrate_from(
            payload,
            from_version=SchemaVersion(raw_version),
        ).payload

    def migrate_from(
        self,
        payload: JsonObject,
        *,
        from_version: SchemaVersion,
    ) -> JsonMigrationOutcome:
        """Migrate one payload whose stored version is supplied by its owner."""

        if int(from_version) < int(self.baseline) or int(from_version) > int(
            self.current
        ):
            raise ValueError(
                "JsonMigrationChain.migrate_from: schema version is outside the "
                "retained chain; "
                f"owner={self.owner!r} actual={from_version!r} "
                f"baseline={self.baseline!r} current={self.current!r}"
            )
        migrated = payload
        losses: list[str] = []
        for step in self.steps[int(from_version) - int(self.baseline) :]:
            losses.extend(step.losses(migrated))
            migrated = _JSON_OBJECT_ADAPTER.validate_python(step.apply(migrated))
            if self.version_field is None:
                continue
            resulting_version = migrated.get(self.version_field)
            if resulting_version != int(step.to_version):
                raise ValueError(
                    "JsonMigrationChain.migrate_from: migration produced the wrong "
                    "schema version; "
                    f"owner={self.owner!r} from_version={step.from_version!r} "
                    f"expected={step.to_version!r} actual={resulting_version!r}"
                )
        return JsonMigrationOutcome(payload=migrated, losses=tuple(losses))


def without_field_paths(
    node: Mapping[str, object],
    paths: frozenset[JsonFieldPath],
    *,
    location: str,
) -> JsonObject:
    """`node` with every field the paths name removed.

    A path is read from the payload root: `("definition", "event_subscription_id")`
    names one field two hops in, and `("history", "raw_tail",
    SequenceWalk.EACH_ELEMENT, "tool_calls")` names one field of every element of
    a list. A path whose carrier is absent or null removes nothing, because a
    payload written before the carrier existed is not a defect; a carrier that is
    present and is not the kind its segment expects is, and `location` tells the
    raised error which caller reached it.
    """

    if not paths:
        raise ValueError(
            f"without_field_paths.paths: expected at least one; {location}"
        )
    if not location.strip():
        raise ValueError("without_field_paths.location: expected non-empty text")
    current: dict[str, object] = dict(node)
    for path in sorted(paths, key=_path_order):
        if not path:
            raise ValueError(
                f"without_field_paths.paths: a path must name a field; {location}"
            )
        current = _without_field_path(current, path, location=location)
    return _JSON_OBJECT_ADAPTER.validate_python(current)


def _path_order(path: JsonFieldPath) -> tuple[str, ...]:
    """Order paths deterministically, so one rewrite reads like the next."""

    return tuple(
        segment if isinstance(segment, str) else segment.value for segment in path
    )


def _without_field_path(
    node: dict[str, object],
    path: JsonFieldPath,
    *,
    location: str,
) -> dict[str, object]:
    head, *rest = path
    if not rest:
        if not isinstance(head, str):
            raise ValueError(
                f"{location}: a path must end in a field key; path={path!r}"
            )
        if head not in node:
            return node
        return {key: value for key, value in node.items() if key != head}
    if not isinstance(head, str):
        raise ValueError(
            f"{location}: a sequence segment must follow a key; path={path!r}"
        )
    carrier = node.get(head)
    if carrier is None:
        return node
    return {**node, head: _descend(carrier, tuple(rest), head, location=location)}


def _descend(
    carrier: object,
    path: JsonFieldPath,
    segment: str,
    *,
    location: str,
) -> object:
    if path[0] is SequenceWalk.EACH_ELEMENT:
        if not isinstance(carrier, list):
            raise ValueError(
                f"{location}: expected a list or null at {segment!r}; "
                f"path={path!r} actual={type(carrier).__name__}"
            )
        return [
            _without_field_path(
                _require_object(element, segment, location=location),
                tuple(path[1:]),
                location=location,
            )
            for element in carrier
        ]
    return _without_field_path(
        _require_object(carrier, segment, location=location),
        path,
        location=location,
    )


def _require_object(
    value: object,
    segment: str,
    *,
    location: str,
) -> dict[str, object]:
    if not is_string_object_dict(value):
        raise ValueError(
            f"{location}: expected an object at {segment!r}; "
            f"actual={type(value).__name__}"
        )
    return dict(value)


__all__ = [
    "JsonFieldPath",
    "JsonMigrationChain",
    "JsonMigrationOutcome",
    "JsonMigrationStep",
    "JsonObjectLossDescription",
    "JsonObjectMigration",
    "SequenceWalk",
    "without_field_paths",
]
