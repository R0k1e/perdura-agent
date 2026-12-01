"""Strict decoding for kernel syscall results entering the sandbox runtime."""

from __future__ import annotations


def validate_syscall_result_object(
    result: object,
    *,
    context: str,
) -> dict[str, object]:
    if not isinstance(result, dict):
        raise RuntimeError(
            "location=infra.runtime.sandbox.syscall_result."
            "validate_syscall_result_object; "
            "reason=kernel syscall result must be a dictionary; "
            f"context={context}; actual_type={type(result).__name__}"
        )
    validated: dict[str, object] = {}
    for key, value in result.items():
        if not isinstance(key, str):
            raise RuntimeError(
                "location=infra.runtime.sandbox.syscall_result."
                "validate_syscall_result_object; "
                "reason=kernel syscall result keys must be strings; "
                f"context={context}; invalid_key={key!r}; "
                f"key_type={type(key).__name__}"
            )
        validated[key] = value
    return validated


__all__ = ["validate_syscall_result_object"]
