"""The model a recorded Step inference request named."""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationRecord


def recorded_model_id(operation: OperationRecord) -> str | None:
    """The model a recorded inference request named, when it names one."""

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    driver = arguments.get("driver")
    if not isinstance(driver, dict):
        return None
    model_id = driver.get("model_id")
    return model_id if isinstance(model_id, str) else None


__all__ = ["recorded_model_id"]
