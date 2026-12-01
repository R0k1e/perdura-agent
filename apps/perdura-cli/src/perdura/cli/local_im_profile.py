"""Local-only IM profile descriptor handoff shared by `run` and `session`.

A filesystem descriptor path is local CLI-boundary input: it must never be
placed in Context creation options or the Public HTTP schema, and it can only be resolved on
the machine that reads the file.
"""

from __future__ import annotations

import json
from pathlib import Path

from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.abi.json import JsonObject
from perdura.app.application_boundary import BoundaryProblem, ValidationBoundaryError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from returns.result import Failure, Result, Success

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


class LocalIMProfileInput(BaseModel):
    """Local-only descriptor handoff for one Job-scoped IM profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    name: str = Field(default="main", min_length=1)
    descriptor_path: str = Field(min_length=1)

    @field_validator("platform", "name", "descriptor_path")
    @classmethod
    def _normalize_non_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("im_profile fields must be non-blank")
        return normalized


def load_local_im_profile(
    profile: LocalIMProfileInput,
) -> Result[ContextCreationIMProfile, ValidationBoundaryError]:
    try:
        raw_descriptor = json.loads(
            Path(profile.descriptor_path).read_text(encoding="utf-8")
        )
        descriptor = _JSON_OBJECT_ADAPTER.validate_python(raw_descriptor)
        return Success(
            ContextCreationIMProfile(
                platform=profile.platform,
                name=profile.name,
                fields=descriptor,
            )
        )
    except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
        return Failure(
            ValidationBoundaryError(
                problem=BoundaryProblem(
                    message=(
                        "local_im_profile.load_local_im_profile: descriptor could "
                        f"not be loaded for platform={profile.platform!r} "
                        f"name={profile.name!r}; {exc}"
                    )
                )
            )
        )


__all__ = (
    "LocalIMProfileInput",
    "load_local_im_profile",
)
