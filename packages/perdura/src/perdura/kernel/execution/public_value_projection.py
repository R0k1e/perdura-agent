"""Public JSON projection for Python Task return values.

The Python value reference remains the semantic return authority. This module
only creates the public representation an external Run may publish, while the
value is still live in the sandbox.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum, unique
from typing import Annotated

from perdura.abi.json import (
    JsonValue,
    is_boundary_path,
    project_boundary_model,
    project_boundary_path,
    validate_json_value,
)
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.plugin.security import OpaqueSecretRef, agent_json_of_secret_ref
from perdura.abi.tool.handle import BaseHandle
from pydantic import BaseModel, ConfigDict
from pydantic import JsonValue as SchemaJsonValue
from pydantic_core import to_jsonable_python


@unique
class PythonValueProjectionMode(StrEnum):
    JSON = "json"
    TEXT = "text"
    EXCERPT = "excerpt"


class PythonValuePublicProjection(BaseModel):
    """One immutable public representation of a live Python return value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: Annotated[
        SchemaJsonValue,
        ExternalProtocolData(protocol="task.result.public_projection.value"),
    ]
    mode: PythonValueProjectionMode


def project_python_value(
    value: object,
    *,
    fallback_excerpt: str | None,
) -> PythonValuePublicProjection:
    """Produce a legal JSON value without allowing projection to fail a Run.

    Pydantic's JSON-mode serializer owns standard Python encodings, including
    ``pathlib.Path``. Unknown leaves are converted to text only at this
    explicit external-Run boundary. If either serializer or ``str`` raises,
    the producer-side bounded excerpt is the final safe representation.
    """

    try:
        projected = validate_json_value(
            project_agent_json(value)
            if isinstance(value, OpaqueSecretRef | BaseHandle)
            else to_jsonable_python(value),
            location="python_task_return.public_projection.json",
        )
    except Exception:
        try:
            projected = validate_json_value(
                to_jsonable_python(value, fallback=_stringify_value),
                location="python_task_return.public_projection.text",
            )
        except Exception:
            return PythonValuePublicProjection(
                value=_excerpt_projection(value, fallback_excerpt),
                mode=PythonValueProjectionMode.EXCERPT,
            )
        return PythonValuePublicProjection(
            value=projected,
            mode=PythonValueProjectionMode.TEXT,
        )
    return PythonValuePublicProjection(
        value=projected,
        mode=PythonValueProjectionMode.JSON,
    )


def project_runtime_leaf(value: object) -> JsonValue:
    """Project one value the JSON encoder cannot represent by itself."""

    if isinstance(value, type):
        return value.__name__
    if isinstance(value, BaseModel):
        return project_boundary_model(value)
    if is_boundary_path(value):
        return project_boundary_path(value)
    return repr(value)


def project_agent_json(value: object) -> JsonValue:
    """Project a Handle, a placeholder, a path, or a nested tool outcome."""

    if isinstance(value, OpaqueSecretRef):
        return agent_json_of_secret_ref(value)
    if isinstance(value, BaseHandle):
        return project_agent_json(value.tool_result_data())
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping):
        return {str(key): project_agent_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [project_agent_json(item) for item in value]
    return project_runtime_leaf(value)


def _stringify_value(value: object) -> str:
    return str(value)


def _excerpt_projection(value: object, fallback_excerpt: str | None) -> str:
    if fallback_excerpt is not None:
        return fallback_excerpt
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__module__}.{type(value).__qualname__}>"


__all__ = [
    "PythonValueProjectionMode",
    "PythonValuePublicProjection",
    "project_agent_json",
    "project_python_value",
    "project_runtime_leaf",
]
