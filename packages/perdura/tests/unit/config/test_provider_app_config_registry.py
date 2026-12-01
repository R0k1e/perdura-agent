from __future__ import annotations

import pytest
from perdura.app.config.provider_app_registry import (
    ProviderAppConfigDefinition,
    ProviderAppConfigRegistry,
)
from perdura.primitive.secrets import EnvRef
from pydantic import BaseModel, ConfigDict, ValidationError


def _set_attribute(target: object, attribute: str, value: object) -> None:
    setattr(target, attribute, value)


class _SecureProviderConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint: str = "https://example.test"
    api_key: EnvRef


class _OpenProviderConfig(BaseModel):
    value: str


class _MutableProviderConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    values: list[str]


def _definition() -> ProviderAppConfigDefinition:
    return ProviderAppConfigDefinition(
        provider_id="secure",
        payload_model=_SecureProviderConfig,
        static_paths=("endpoint",),
        secret_paths=("api_key",),
    )


def test_registry_must_close_before_validation() -> None:
    registry = ProviderAppConfigRegistry()
    registry.register(_definition())

    with pytest.raises(ValueError, match="closed"):
        registry.validate({})


def test_registry_rejects_duplicate_provider_and_open_schema() -> None:
    duplicate = ProviderAppConfigRegistry()
    duplicate.register(_definition())
    with pytest.raises(ValueError, match="duplicate"):
        duplicate.register(_definition())

    open_schema = ProviderAppConfigRegistry()
    with pytest.raises(ValueError, match="frozen"):
        open_schema.register(
            ProviderAppConfigDefinition(
                provider_id="open",
                payload_model=_OpenProviderConfig,
                static_paths=("value",),
                secret_paths=(),
            )
        )

    mutable_schema = ProviderAppConfigRegistry()
    with pytest.raises(ValueError, match="mutable"):
        mutable_schema.register(
            ProviderAppConfigDefinition(
                provider_id="mutable",
                payload_model=_MutableProviderConfig,
                static_paths=("values",),
                secret_paths=(),
            )
        )


def test_registry_rejects_overlapping_or_unclassified_provider_fields() -> None:
    overlap = ProviderAppConfigRegistry()
    with pytest.raises(ValueError, match="exactly one"):
        overlap.register(
            ProviderAppConfigDefinition(
                provider_id="secure",
                payload_model=_SecureProviderConfig,
                static_paths=("endpoint", "api_key"),
                secret_paths=("api_key",),
            )
        )

    missing = ProviderAppConfigRegistry()
    with pytest.raises(ValueError, match="exactly one"):
        missing.register(
            ProviderAppConfigDefinition(
                provider_id="secure",
                payload_model=_SecureProviderConfig,
                static_paths=("endpoint",),
                secret_paths=(),
            )
        )


def test_closed_registry_validates_payload_and_rejects_plaintext_secret() -> None:
    registry = ProviderAppConfigRegistry()
    registry.register(_definition())
    registry.close()

    entries = registry.validate(
        {
            "secure": {
                "endpoint": "https://api.example.test",
                "api_key": {"kind": "env_ref", "env_name": "SECURE_API_KEY"},
            }
        }
    )

    assert entries[0].provider_id == "secure"
    assert isinstance(entries[0].payload, _SecureProviderConfig)
    assert entries[0].payload.endpoint == "https://api.example.test"
    assert entries[0].payload.api_key.env_name == "SECURE_API_KEY"
    with pytest.raises(ValidationError):
        _set_attribute(
            entries[0].payload,
            "endpoint",
            "https://mutable.example.test",
        )
    with pytest.raises(ValueError, match="api_key"):
        registry.validate(
            {
                "secure": {
                    "endpoint": "https://api.example.test",
                    "api_key": "plaintext",  # pragma: allowlist secret
                }
            }
        )
    with pytest.raises(ValueError, match="unexpected"):
        registry.validate(
            {
                "secure": {
                    "endpoint": "https://api.example.test",
                    "api_key": {
                        "kind": "env_ref",
                        "env_name": "SECURE_API_KEY",
                        "unexpected": True,
                    },
                }
            }
        )


def test_closed_registry_rejects_unknown_provider_and_extra_payload_field() -> None:
    registry = ProviderAppConfigRegistry()
    registry.register(_definition())
    registry.close()

    with pytest.raises(ValueError, match="missing"):
        registry.validate({"missing": {}})
    with pytest.raises(ValueError, match="unexpected"):
        registry.validate(
            {
                "secure": {
                    "api_key": {"kind": "env_ref", "env_name": "KEY"},
                    "unexpected": True,
                }
            }
        )
