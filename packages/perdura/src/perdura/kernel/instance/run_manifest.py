"""The durable record of the context bounds one run started under."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

RECORD_RUN_MANIFEST = CommandName("instance.record_run_manifest")
RUN_MANIFEST_RECORDED_NAME: MessageName = parse_message_name(
    "instance.run_manifest_recorded"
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


RUN_MANIFEST_MIGRATIONS = JsonMigrationChain(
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


def record_run_manifest(tx: InstanceTransaction, data: RecordRunManifest) -> None:
    tx.fact(RUN_MANIFEST_RECORDED_NAME, project_run_manifest(data.bounds))


__all__ = [
    "RECORD_RUN_MANIFEST",
    "RUN_MANIFEST_RECORDED_NAME",
    "RecordRunManifest",
    "RunContextBounds",
    "RunManifestRecorded",
    "project_run_manifest",
    "record_run_manifest",
]
