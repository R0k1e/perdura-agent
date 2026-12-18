"""The durable record of the context bounds one run started under."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

RECORD_RUN_MANIFEST = CommandName("instance.record_run_manifest")
RUN_MANIFEST_RECORDED_NAME: MessageName = parse_message_name(
    "instance.run_manifest_recorded"
)

_RUN_MANIFEST_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:backend"),
)


class RunContextBounds(BaseModel):
    """The context bounds in effect when a run started.

    ``context_window`` is the default model's provider context window, absent
    when no default model is configured.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation_window: int = Field(ge=1)
    observation_window_ceiling: int = Field(ge=1)
    context_window: int | None = Field(default=None, ge=1)


class RecordRunManifest(BaseModel):
    """Complete deterministic input for one run-manifest decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bounds: RunContextBounds
    message_id: MessageId
    occurred_at: OccurredAt


class RunManifestRecorded(BaseModel):
    """The only durable statement of the context bounds a run started under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation_window: int
    observation_window_ceiling: int
    context_window: int | None


def project_run_manifest(bounds: RunContextBounds) -> RunManifestRecorded:
    """Resolve the bounds into the exact shape the log records."""

    return RunManifestRecorded(**bounds.model_dump())


def _migrate_run_manifest_v1(payload: JsonObject) -> JsonObject:
    """A manifest written before the projection revision keeps its old meaning.

    Revision 0 is the historical window-management record. It is not an
    ordinary transcript and not a state-projecting record of the new revision.
    """

    return {
        **payload,
        "projection_id": None,
        "projection_revision": 0,
        "transcript_presentation": None,
    }


_RUN_MANIFEST_MIGRATIONS = JsonMigrationChain(
    owner="instance.run_manifest_recorded",
    version_field=None,
    baseline=SchemaVersion(1),
    current=SchemaVersion(3),
    steps=(
        JsonMigrationStep(
            from_version=SchemaVersion(1),
            to_version=SchemaVersion(2),
            removes=frozenset(),
            introduces=frozenset(
                {
                    ("projection_id",),
                    ("projection_revision",),
                    ("transcript_presentation",),
                }
            ),
            migrate=_migrate_run_manifest_v1,
        ),
        JsonMigrationStep(
            from_version=SchemaVersion(2),
            to_version=SchemaVersion(3),
            removes=frozenset(
                {
                    ("level",),
                    ("namespace_persistence",),
                    ("past_is_retrievable",),
                    ("commitment_authority",),
                    ("event_wake",),
                    ("context_bounded",),
                    ("effect_settlement",),
                    ("guide",),
                    ("research_reason",),
                    ("projection_id",),
                    ("projection_revision",),
                    ("transcript_presentation",),
                }
            ),
            introduces=frozenset(),
        ),
    ),
)


def decide_record_run_manifest(command: RecordRunManifest) -> tuple[Message, ...]:
    """Produce exactly one durable run-manifest fact."""

    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=RUN_MANIFEST_RECORDED_NAME,
                source=_RUN_MANIFEST_SOURCE,
                at=command.occurred_at,
                caused_by=None,
            ),
            data=project_run_manifest(command.bounds),
        ),
    )


def run_manifest_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECORD_RUN_MANIFEST,
            actor_scope=ActorScope.INSTANCE,
            input_model=RecordRunManifest,
            fingerprint_projector=default_fingerprint_projector(RecordRunManifest),
            authorizer=_authorize_record_run_manifest,
            decision=_decide_record_run_manifest,
            emitted_message_names=(RUN_MANIFEST_RECORDED_NAME,),
        ),
    )


def run_manifest_message_definitions(
    reducer: MessageReducer,
) -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_MANIFEST_RECORDED_NAME,
            scope=MessageScope.INSTANCE,
            payload=RunManifestRecorded,
            schema_version=SchemaVersion(3),
            reducer=reducer,
            migration_chain=_RUN_MANIFEST_MIGRATIONS,
        ),
    )


def _record_run_manifest(data: BaseModel) -> RecordRunManifest:
    return require_closed_frozen_model_instance(
        data,
        model_type=RecordRunManifest,
        location="instance definitions RecordRunManifest",
    )


def _authorize_record_run_manifest(data: BaseModel, state: BaseModel) -> bool:
    del state
    _record_run_manifest(data)
    return True


def _decide_record_run_manifest(
    data: BaseModel,
    state: BaseModel,
) -> tuple[Message, ...]:
    del state
    return decide_record_run_manifest(_record_run_manifest(data))


__all__ = [
    "RECORD_RUN_MANIFEST",
    "RUN_MANIFEST_RECORDED_NAME",
    "RecordRunManifest",
    "RunContextBounds",
    "RunManifestRecorded",
    "decide_record_run_manifest",
    "project_run_manifest",
    "run_manifest_command_definitions",
    "run_manifest_message_definitions",
]
