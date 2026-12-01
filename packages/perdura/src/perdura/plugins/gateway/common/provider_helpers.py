"""Shared helpers for gateway provider plugins."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.gateway import (
    IMSetupField,
)
from perdura.abi.plugin.localized_text import LocalizedText
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretArg,
    SecretResolverPort,
)


def require_str(args: dict[str, object], key: str, *, caller: str) -> str:
    value = str(args.get(key) or "")
    if value:
        return value
    raise ValueError(f"{caller}: {key} is required")


def optional_str(args: dict[str, object], key: str) -> str:
    return str(args.get(key) or "")


def optional_path_str(args: dict[str, object], key: str) -> str:
    value = optional_str(args, key)
    if not value:
        return ""
    return str(Path(value).expanduser())


def int_arg(args: dict[str, object], key: str, default: int) -> int:
    value = args.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, str | bytes | bytearray | int | float):
        return int(value)
    raise TypeError(f"gateway provider: {key} must be an integer")


def bool_arg(args: dict[str, object], key: str, default: bool) -> bool:
    value = args.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise TypeError(f"gateway provider: {key} must be a boolean")


def setup_field(
    key: str,
    label: LocalizedText,
    helper: LocalizedText,
    *,
    required: bool = False,
    secret: bool = False,
    advanced: bool = False,
    system_written: bool = False,
    source_url: str = "",
    validation_hint: LocalizedText = "",
) -> IMSetupField:
    return IMSetupField(
        key=key,
        label=label,
        required=required,
        secret=secret,
        advanced=advanced,
        system_written=system_written,
        helper=helper,
        source_url=source_url,
        validation_hint=validation_hint,
    )


def secret_arg(
    args: dict[str, object],
    key: str,
    *,
    caller: str,
) -> SecretArg | dict[str, object]:
    value = args.get(key)
    if value is None:
        raise ValueError(f"{caller}: {key} is required")
    if isinstance(value, str | OpaqueSecretRef):
        return value
    if isinstance(value, dict):
        return {str(item_key): item_value for item_key, item_value in value.items()}
    raise TypeError(f"{caller}: {key} must be str or OpaqueSecretRef")


def resolve_optional_persisted_secret_arg(
    config: dict[str, object],
    key: str,
    *,
    secret_resolver: SecretResolverPort,
) -> str:
    value = config.get(key)
    if value is None:
        return ""
    filled = secret_resolver.resolve_allowed(
        secret_arg(config, key, caller="gateway.restore"),
        sink="im.credential",
    )
    if not isinstance(filled.value, str):
        raise TypeError(
            f"im.credential must fill to text; got {type(filled.value).__qualname__!r}"
        )
    return filled.value
