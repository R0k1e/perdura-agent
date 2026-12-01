from __future__ import annotations

import pytest
from perdura.primitive.identities import (
    ModelId,
    normalized_model_id,
    require_model_id,
)


@pytest.mark.parametrize("value", (None, "", "   ", 0, object()))
def test_normalized_model_id_treats_missing_or_invalid_input_as_absent(
    value: object,
) -> None:
    assert normalized_model_id(value) is None


def test_normalized_model_id_returns_trimmed_opaque_identity() -> None:
    normalized = normalized_model_id("  provider/model  ")

    assert normalized == ModelId("provider/model")


def test_require_model_id_rejects_absent_identifier_with_boundary_name() -> None:
    with pytest.raises(ValueError):
        require_model_id("  ", field_name="default_model_id")
