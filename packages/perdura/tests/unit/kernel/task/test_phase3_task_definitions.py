"""The internal execution fact catalog is closed."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition
from perdura.kernel.run.definitions import run_message_definitions
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
)


def test_run_fact_catalog_contains_no_presentation_policy() -> None:
    definitions = run_message_definitions()

    expected_names = (
        RUN_STARTED,
        RUN_FAILED,
        RUN_CANCEL_REQUESTED,
        RUN_PAUSE_REQUESTED,
        STEP_STARTED,
        STEP_EXIT_RECORDED,
    )
    assert tuple(definition.name for definition in definitions) == expected_names
    assert all(isinstance(definition, MessageDefinition) for definition in definitions)
    assert all(not hasattr(definition, "transform") for definition in definitions)
