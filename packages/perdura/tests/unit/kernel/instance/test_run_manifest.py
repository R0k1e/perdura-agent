"""A run records the context bounds it started under."""

from __future__ import annotations

import pytest
from helpers.instance_rows import InstanceDesk, run_command
from helpers.instance_state import build_empty_instance_state
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.instance.definitions import (
    INSTANCE_COMMANDS,
    build_instance_message_definitions,
    instance_message_definitions,
)
from perdura.kernel.instance.rows import INSTANCE_KINDS
from perdura.kernel.instance.run_manifest import (
    RECORD_RUN_MANIFEST,
    RUN_MANIFEST_RECORDED_NAME,
    RecordRunManifest,
    RunContextBounds,
    RunManifestRecorded,
)
from perdura.primitive.identities import MessageId, OccurredAt, SchemaVersion
from pydantic import ValidationError

_MESSAGE_ID = MessageId("run-manifest-1")
_AT = OccurredAt(1.0)
_BOUNDS = RunContextBounds(
    observation_window=3, observation_window_ceiling=9, context_window=200_000
)


def _command() -> RecordRunManifest:
    return RecordRunManifest(
        bounds=_BOUNDS,
        message_id=_MESSAGE_ID,
        occurred_at=_AT,
    )


def _definition():
    return next(
        item
        for item in instance_message_definitions()
        if item.name == RUN_MANIFEST_RECORDED_NAME
    )


def test_the_fact_states_the_bounds_the_run_started_with() -> None:
    _rows, (message,) = run_command(build_empty_instance_state(), _command())

    assert message.meta.name == RUN_MANIFEST_RECORDED_NAME
    assert message.meta.id == _MESSAGE_ID
    assert message.data == RunManifestRecorded(
        observation_window=3,
        observation_window_ceiling=9,
        context_window=200_000,
    )


def test_the_manifest_is_a_registered_instance_command_and_message() -> None:
    messages = build_instance_message_definitions()

    definition = messages.resolve_current(RUN_MANIFEST_RECORDED_NAME)

    assert definition.scope is MessageScope.INSTANCE
    assert definition.payload is RunManifestRecorded
    assert RECORD_RUN_MANIFEST in INSTANCE_COMMANDS


@pytest.mark.parametrize("version", [1, 2])
def test_an_earlier_manifest_is_read_as_its_bounds(version: int) -> None:
    earlier = {
        "level": "full",
        "namespace_persistence": True,
        "past_is_retrievable": True,
        "commitment_authority": True,
        "event_wake": True,
        "context_bounded": True,
        "effect_settlement": True,
        "guide": True,
        "research_reason": None,
        "observation_window": 3,
        "observation_window_ceiling": 9,
        "context_window": None,
    }
    if version == 2:
        earlier = {
            **earlier,
            "projection_id": "pi-context-projection",
            "projection_revision": 1,
            "transcript_presentation": "state_projecting",
        }

    decoded = _definition().decode_payload(earlier, from_version=SchemaVersion(version))

    assert decoded == RunManifestRecorded(
        observation_window=3, observation_window_ceiling=9, context_window=None
    )
    with pytest.raises(ValidationError):
        RunManifestRecorded.model_validate(earlier)


def test_the_manifest_changes_no_object() -> None:
    desk = InstanceDesk(build_empty_instance_state())
    before = {kind.name: desk.held.all(kind) for kind in INSTANCE_KINDS}

    desk.run(_command())

    assert {kind.name: desk.held.all(kind) for kind in INSTANCE_KINDS} == before
