"""Store a Run configuration as what it alone states and parts others share.

A settings change gives the next Run a new configuration that differs from the
last one in a revision number and perhaps one field. The stored record of a
configuration therefore holds the revisions of its lineage and its short
fields, and names each longer field by content. The Context keeps one copy of
each such field. The reference of a configuration still names its full
canonical body, so a Run keeps the reference it was admitted with.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256

from perdura.abi.context import ContextRevision
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from perdura.kernel.context.resolution import (
    ContextConfigurationScope,
    ResolvedContext,
    ResolvedPermissionDeclarations,
    ResolvedPlugin,
    ResolvedSecret,
    SettingOrigin,
)
from perdura.kernel.run.configuration_storage import (
    RunConfigurationRef,
    configuration_ref,
)
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import ContextId
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, Field

# A shorter field stands in the record itself: its digest would be no smaller.
_INLINE_CHARACTERS = 128


class RunConfigurationPart(BaseModel):
    """One field of Run configurations, kept once by content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    value: JsonValue


class StoredRunConfiguration(BaseModel):
    """One Run configuration, its long fields named by content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: RunConfigurationRef
    # The revision of each lineage member, in lineage order. Every origin a
    # configuration names is a lineage member, so these restore them all.
    revisions: tuple[int, ...]
    fields: dict[str, JsonValue]
    parts: dict[str, str]

    def hydrate(self, part: Callable[[str], JsonValue]) -> ResolvedContext:
        shared = ResolvedContext.model_validate(
            self.fields | {name: part(digest) for name, digest in self.parts.items()},
            context=INTERNAL_REVALIDATION_CONTEXT,
        )
        configuration = _at_revisions(
            shared,
            {
                member.context_id: ContextRevision(
                    context_id=member.context_id, revision=revision
                )
                for member, revision in zip(shared.lineage, self.revisions, strict=True)
            },
        )
        if configuration_ref(configuration) != self.reference:
            raise ValueError("Run configuration parts do not match their reference")
        return configuration


class _Divided(BaseModel):
    model_config = ConfigDict(frozen=True)

    record: StoredRunConfiguration
    parts: tuple[RunConfigurationPart, ...]


_DIVIDED: DerivedIndex[ResolvedContext, _Divided] = DerivedIndex()


def _at_revisions(
    configuration: ResolvedContext, members: Mapping[ContextId, ContextRevision]
) -> ResolvedContext:
    def moved[
        ItemT: (
            SettingOrigin,
            ResolvedPlugin,
            ResolvedSecret,
            ResolvedPermissionDeclarations,
            ContextConfigurationScope,
        )
    ](items: tuple[ItemT, ...]) -> tuple[ItemT, ...]:
        return tuple(
            item
            if item.origin is None
            else item.model_copy(update={"origin": members[item.origin.context_id]})
            for item in items
        )

    return configuration.model_copy(
        update={
            "lineage": tuple(
                members[member.context_id] for member in configuration.lineage
            ),
            "setting_origins": moved(configuration.setting_origins),
            "plugins": moved(configuration.plugins),
            "secrets": moved(configuration.secrets),
            "permission_scopes": moved(configuration.permission_scopes),
            "configuration_scopes": moved(configuration.configuration_scopes),
        }
    )


def _divided(configuration: ResolvedContext) -> _Divided:
    def divide() -> _Divided:
        shared = _at_revisions(
            configuration,
            {
                member.context_id: member.model_copy(update={"revision": 0})
                for member in configuration.lineage
            },
        )
        fields: dict[str, JsonValue] = {}
        named: dict[str, str] = {}
        parts: list[RunConfigurationPart] = []
        for name, value in shared.model_dump(mode="json").items():
            body = canonical_json(value)
            if len(body) <= _INLINE_CHARACTERS:
                fields[name] = value
                continue
            digest = sha256(body.encode("utf-8")).hexdigest()
            named[name] = digest
            parts.append(RunConfigurationPart(sha256=digest, value=value))
        return _Divided(
            record=StoredRunConfiguration(
                reference=configuration_ref(configuration),
                revisions=tuple(member.revision for member in configuration.lineage),
                fields=fields,
                parts=named,
            ),
            parts=tuple(parts),
        )

    return _DIVIDED.of(configuration, divide)


def stored_configuration(configuration: ResolvedContext) -> StoredRunConfiguration:
    return _divided(configuration).record


def configuration_parts(
    configurations: Iterable[ResolvedContext],
) -> tuple[RunConfigurationPart, ...]:
    """The distinct parts these configurations name, in the order first named."""

    distinct: dict[str, RunConfigurationPart] = {}
    for configuration in configurations:
        for part in _divided(configuration).parts:
            distinct.setdefault(part.sha256, part)
    return tuple(distinct.values())


def stored_configuration_digest(
    stored: ResolvedContext | StoredRunConfiguration,
) -> str:
    """The digest a stored configuration is kept under, whichever its form."""

    if isinstance(stored, StoredRunConfiguration):
        return stored.reference.sha256
    return configuration_ref(stored).sha256


def restored_configurations(
    stored: Iterable[ResolvedContext | StoredRunConfiguration],
    parts: Iterable[RunConfigurationPart],
) -> dict[str, ResolvedContext]:
    """Every stored configuration by its digest, with its parts put back."""

    values = {part.sha256: part.value for part in parts}

    def value(digest: str) -> JsonValue:
        if digest not in values:
            raise ValueError("Run configuration names a part its owner does not hold")
        return values[digest]

    return {
        stored_configuration_digest(item): item.hydrate(value)
        if isinstance(item, StoredRunConfiguration)
        else item
        for item in stored
    }


__all__ = [
    "RunConfigurationPart",
    "StoredRunConfiguration",
    "configuration_parts",
    "restored_configurations",
    "stored_configuration",
    "stored_configuration_digest",
]
