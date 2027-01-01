"""Context creation carries an Agent's instructions and no work."""

import pytest
from perdura.abi.execution.context_operations import ContextCreateOptions


def test_context_creation_keeps_its_instructions() -> None:
    created = ContextCreateOptions(instructions="Read sources")
    assert created.instructions == "Read sources"


def test_a_recorded_creation_with_a_goal_reads_as_its_instructions() -> None:
    recorded = ContextCreateOptions.model_validate(
        {
            "goal": "Read sources",
            "arguments_ref": None,
            "return_contract_ref": None,
            "files": [],
        }
    )
    assert recorded == ContextCreateOptions(instructions="Read sources")


@pytest.mark.parametrize(
    "fields",
    [
        {"instructions": " "},
        {"context_id": "existing"},
        {"name": "Research"},
        {"priority": 0},
    ],
)
def test_invalid_invocations_refused_before_host_admission(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        ContextCreateOptions.model_validate({"instructions": "Read sources", **fields})
