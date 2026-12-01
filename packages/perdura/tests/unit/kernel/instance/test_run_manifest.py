"""A run records the configuration it resolved, resolved rather than named."""

from __future__ import annotations

import pytest
from helpers.instance_state import build_empty_instance_state
from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.ablation import AblationLevel, AblationPolicy, ResearchSubAblation
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
    instance_message_definitions,
)
from perdura.kernel.instance.run_manifest import (
    PI_CONTEXT_PROJECTION_ID,
    PI_CONTEXT_PROJECTION_REVISION,
    RECORD_RUN_MANIFEST,
    RUN_MANIFEST_RECORDED_NAME,
    RecordRunManifest,
    RunContextBounds,
    RunManifestRecorded,
    decide_record_run_manifest,
    project_run_manifest,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import MessageId, OccurredAt, SchemaVersion
from pydantic import BaseModel, ValidationError

_MESSAGE_ID = MessageId("run-manifest-1")
_AT = OccurredAt(1.0)
_BOUNDS = RunContextBounds(
    observation_window=3, observation_window_ceiling=9, context_window=200_000
)


def _command(policy: AblationPolicy) -> RecordRunManifest:
    return RecordRunManifest(
        policy=policy,
        bounds=_BOUNDS,
        message_id=_MESSAGE_ID,
        occurred_at=_AT,
    )


def _resource_invalid(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return False


def test_the_fact_states_every_switch_the_run_resolved() -> None:
    (message,) = decide_record_run_manifest(_command(AblationPolicy()))

    assert message.meta.name == RUN_MANIFEST_RECORDED_NAME
    assert message.meta.id == _MESSAGE_ID
    assert message.data == RunManifestRecorded(
        level=AblationLevel.FULL,
        namespace_persistence=True,
        past_is_retrievable=True,
        commitment_authority=True,
        event_wake=True,
        context_bounded=True,
        effect_settlement=True,
        guide=True,
        research_reason=None,
        observation_window=3,
        observation_window_ceiling=9,
        context_window=200_000,
        projection_id=PI_CONTEXT_PROJECTION_ID,
        projection_revision=PI_CONTEXT_PROJECTION_REVISION,
        transcript_presentation=TranscriptPresentation.STATE_PROJECTING,
    )


@pytest.mark.parametrize(
    "level",
    list(AblationLevel),
)
def test_a_recorded_manifest_needs_no_preset_table_to_be_read(
    level: AblationLevel,
) -> None:
    policy = AblationPolicy(level=level)

    recorded = project_run_manifest(policy, _BOUNDS).model_dump()

    assert recorded["level"] is level
    assert {
        name: recorded[name] for name in policy.switch_states()
    } == policy.switch_states()


def test_a_research_withdrawal_reaches_the_record_with_its_reason() -> None:
    recorded = project_run_manifest(
        AblationPolicy(
            research=ResearchSubAblation(effect_settlement=False, reason="appendix A.2")
        ),
        _BOUNDS,
    )

    assert recorded.effect_settlement is False
    assert recorded.research_reason == "appendix A.2"


def test_the_manifest_is_a_registered_instance_command_and_message() -> None:
    messages = build_instance_message_definitions()
    effective, _installer = compose_effective_message_definition_registry(messages)
    commands = build_instance_command_definitions(
        message_definitions=effective,
        resource_integrity_validator=_resource_invalid,
    )

    definition = messages.resolve(RUN_MANIFEST_RECORDED_NAME, SchemaVersion(1))
    command = commands.resolve(RECORD_RUN_MANIFEST)

    assert definition.scope is MessageScope.INSTANCE
    assert definition.payload is RunManifestRecorded
    assert command.emitted_message_names == (RUN_MANIFEST_RECORDED_NAME,)


def test_minus_pi_records_the_ordinary_transcript() -> None:
    recorded = project_run_manifest(
        AblationPolicy(level=AblationLevel.MINUS_PI), _BOUNDS
    )

    assert recorded.projection_id == PI_CONTEXT_PROJECTION_ID
    assert recorded.projection_revision == PI_CONTEXT_PROJECTION_REVISION
    assert (
        recorded.transcript_presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT
    )
    assert recorded.context_bounded is False


def test_a_v1_manifest_keeps_the_historical_meaning() -> None:
    definition = next(
        item
        for item in instance_message_definitions()
        if item.name == RUN_MANIFEST_RECORDED_NAME
    )
    legacy = {
        "level": "minus_pi",
        "namespace_persistence": True,
        "past_is_retrievable": True,
        "commitment_authority": True,
        "event_wake": True,
        "context_bounded": False,
        "effect_settlement": True,
        "guide": True,
        "research_reason": None,
        "observation_window": 3,
        "observation_window_ceiling": 9,
        "context_window": None,
    }

    decoded = definition.decode_payload(legacy, from_version=SchemaVersion(1))

    assert isinstance(decoded, RunManifestRecorded)
    assert decoded.level is AblationLevel.MINUS_PI
    assert decoded.context_bounded is False
    assert decoded.projection_revision == 0
    assert decoded.projection_id is None
    assert decoded.transcript_presentation is None
    with pytest.raises(ValidationError):
        RunManifestRecorded.model_validate(legacy)


def test_the_manifest_materializes_no_instance_state() -> None:
    definition = next(
        item
        for item in instance_message_definitions()
        if item.name == RUN_MANIFEST_RECORDED_NAME
    )
    initial = build_empty_instance_state()

    reduced = definition.reducer(
        initial,
        decide_record_run_manifest(_command(AblationPolicy()))[0],
    )

    assert reduced == initial
