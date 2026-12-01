from __future__ import annotations

import pytest
from perdura.app.config.secret_io import resolve_optional_env_ref
from perdura.primitive.secrets import (
    ConfigSecretReferenceKind,
    EnvRef,
    SecretName,
)
from pydantic import ValidationError


def _set_attribute(target: object, attribute: str, value: object) -> None:
    setattr(target, attribute, value)


def test_env_ref_is_frozen_reference_without_plaintext() -> None:
    reference = EnvRef(env_name=SecretName("MODEL_KEY"))

    assert reference.kind is ConfigSecretReferenceKind.ENVIRONMENT
    assert reference.model_dump(mode="json") == {
        "kind": "env_ref",
        "env_name": "MODEL_KEY",
    }
    with pytest.raises(ValidationError, match="frozen"):
        _set_attribute(reference, "env_name", SecretName("OTHER"))


def test_env_ref_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        EnvRef.model_validate(
            {"kind": "env_ref", "env_name": "MODEL_KEY", "value": "forbidden"}
        )


def test_plaintext_resolution_occurs_only_in_secret_io_adapter() -> None:
    reference = EnvRef(env_name=SecretName("MODEL_KEY"))

    assert resolve_optional_env_ref(reference, {"MODEL_KEY": "secret-value"}) == (
        "secret-value"
    )
    assert resolve_optional_env_ref(reference, {}) is None
    assert resolve_optional_env_ref(None, {"MODEL_KEY": "secret-value"}) is None
