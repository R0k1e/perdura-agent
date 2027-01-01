from __future__ import annotations

import pytest
from perdura.app.config.scoped_settings import ScopedSettingsPatch
from pydantic import ValidationError


def test_runtime_otel_patch_is_rejected_as_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ScopedSettingsPatch.model_validate(
            {"execution": {"otel": {"service_name": "runtime-write"}}}
        )
