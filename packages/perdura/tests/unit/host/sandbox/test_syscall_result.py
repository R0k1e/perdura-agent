from __future__ import annotations

import pytest
from perdura.infra.runtime.sandbox.syscall_result import validate_syscall_result_object


def test_validate_syscall_result_object_returns_validated_copy() -> None:
    original: dict[str, object] = {"value": 7, "source": "sandbox"}

    validated = validate_syscall_result_object(original, context="entropy.bytes result")

    assert validated == original
    assert validated is not original


@pytest.mark.parametrize("value", [None, "invalid", [1, 2]])
def test_validate_syscall_result_object_rejects_non_object_result(
    value: object,
) -> None:
    with pytest.raises(RuntimeError) as raised:
        validate_syscall_result_object(value, context="entropy.bytes result")

    message = str(raised.value)
    assert (
        "location=infra.runtime.sandbox.syscall_result."
        "validate_syscall_result_object" in message
    )
    assert "context=entropy.bytes result" in message
    assert f"actual_type={type(value).__name__}" in message


def test_validate_syscall_result_object_rejects_non_string_key() -> None:
    with pytest.raises(RuntimeError) as raised:
        validate_syscall_result_object({1: "invalid"}, context="entropy.bytes result")

    message = str(raised.value)
    assert (
        "location=infra.runtime.sandbox.syscall_result."
        "validate_syscall_result_object" in message
    )
    assert "context=entropy.bytes result" in message
    assert "invalid_key=1" in message
    assert "key_type=int" in message
