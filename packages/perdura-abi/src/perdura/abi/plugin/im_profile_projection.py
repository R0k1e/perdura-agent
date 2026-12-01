"""Pure IM Plugin configuration projection helpers."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import is_string_object_mapping
from perdura.abi.plugin.security import OpaqueSecretRef


def im_config_display_values(values: Mapping[str, object]) -> dict[str, object]:
    """Project one stored IM payload into what a surface displays.

    A stored credential is present as a reference; a surface shows which field
    is bound, never the credential, so the reference collapses to the name of
    the secret backing it. This is the only reading of a stored payload any
    surface does, so the display shape cannot drift from the stored one.
    """

    raw_profiles = values.get("profiles")
    if raw_profiles is None:
        return {"profiles": []}
    if not isinstance(raw_profiles, list | tuple):
        raise ValueError(
            "im_config_display_values.profiles: expected a list; "
            f"actual_type={type(raw_profiles).__name__!r}"
        )
    profiles: list[dict[str, object]] = []
    for index, raw_profile in enumerate(raw_profiles):
        if not is_string_object_mapping(raw_profile):
            raise ValueError(
                f"im_config_display_values.profiles[{index}]: expected a "
                f"string-keyed object; value={raw_profile!r}"
            )
        raw_name = raw_profile.get("name")
        if not isinstance(raw_name, str) or raw_name.strip() == "":
            raise ValueError(
                f"im_config_display_values.profiles[{index}].name: "
                f"expected a non-empty string; value={raw_name!r}"
            )
        name = raw_name.strip()
        profiles.append(
            {
                "enabled": bool(raw_profile.get("enabled", False)),
                "name": name,
                **(
                    {"account_identity": raw_profile["account_identity"]}
                    if raw_profile.get("account_identity") is not None
                    else {}
                ),
                "fields": _plain_fields(raw_profile.get("fields"), profile=name),
                "secret_refs": _secret_names(
                    raw_profile.get("secret_refs"), profile=name
                ),
            }
        )
    return {"profiles": profiles}


def _plain_fields(value: object, *, profile: str) -> dict[str, str]:
    if value is None:
        return {}
    if not is_string_object_mapping(value):
        raise ValueError(
            "im_config_display_values profile fields: expected a "
            f"string-keyed object; profile={profile!r} value={value!r}"
        )
    normalized: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(item, str):
            raise ValueError(
                "im_config_display_values profile fields: expected "
                f"string values; profile={profile!r} key={key!r} value={item!r}"
            )
        if item != "":
            normalized[key] = item
    return normalized


def _secret_names(value: object, *, profile: str) -> dict[str, str]:
    if value is None:
        return {}
    if not is_string_object_mapping(value):
        raise ValueError(
            "im_config_display_values profile secret_refs: expected a "
            f"string-keyed object; profile={profile!r} value={value!r}"
        )
    return {
        key: OpaqueSecretRef.model_validate(item).name for key, item in value.items()
    }


__all__ = [
    "im_config_display_values",
]
