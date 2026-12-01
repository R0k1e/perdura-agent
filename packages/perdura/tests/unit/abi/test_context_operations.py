"""Native invocation admission retains scope and Python transfer boundaries."""

import pytest
from perdura.abi.execution.context_operations import ContextCreateRequest
from perdura.abi.execution.python_value import PythonValueTransfer


def test_context_creation_keeps_its_goal_and_python_transfers() -> None:
    transfer = PythonValueTransfer(shared_memory_uid="arguments")
    new = ContextCreateRequest(goal="Read sources", arguments_transfer=transfer)
    assert new.goal == "Read sources"
    assert new.arguments_transfer == transfer


@pytest.mark.parametrize(
    "fields",
    [
        {"goal": " "},
        {"context_id": "existing"},
        {"name": "Research"},
        {"priority": 0},
    ],
)
def test_invalid_invocations_refused_before_host_admission(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        ContextCreateRequest.model_validate({"goal": "Read sources", **fields})
