from __future__ import annotations

import pytest
from perdura.app.config.scoped_settings import ScopedSettingsPatch
from perdura.app.config.sections.execution import (
    ExecutionSettingsPatch,
)
from pydantic import BaseModel, ValidationError


@pytest.mark.parametrize(
    ("patch_type", "payload"),
    (
        (ExecutionSettingsPatch, {"otel": {"service_name": "runtime-write"}}),
        (
            ScopedSettingsPatch,
            {"execution": {"otel": {"service_name": "runtime-write"}}},
        ),
    ),
)
def test_runtime_otel_patch_is_rejected_as_an_unknown_field(
    patch_type: type[BaseModel],
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        patch_type.model_validate(payload)
