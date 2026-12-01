from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.configuration import PluginConfigOperatorOwnedField
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, IMSetupContract
from perdura.abi.plugin.gateway_setup_calls import (
    gateway_module,
    gateway_setup_begin_expression,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.security import OpaqueSecretRef
from pydantic import BaseModel, ConfigDict, Field


class IMProfileUpsertRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    platform: str
    name: str = "main"
    owner: IMProfileOwner
    enabled: bool = True
    fields: dict[str, str] = Field(default_factory=dict)
    setup_principal: str = ""
    account_identity: IMAccountPermissionIdentity | None = None


class IMPluginProfileConfig(BaseModel):
    """One persisted IM connection.

    A credential field is present as a reference, in the same shape a reference
    takes anywhere else in a configuration value, so the reader that resolves
    owner-scoped secrets finds it without knowing this structure.

    ``setup_principal`` is the provider's identity of the person who completed
    this connection's interactive setup, as the provider reported it: a WeChat
    user id, which also names their direct conversation, or a Feishu open_id.
    Empty when the provider reports none. Only the setup writes it.
    ``account_identity`` records the public account and service established by
    authentication; it is separate from the person who completed setup.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    name: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    secret_refs: dict[str, OpaqueSecretRef] = Field(default_factory=dict)
    setup_principal: str = ""
    account_identity: IMAccountPermissionIdentity | None = None


IM_SETUP_PRINCIPAL_FIELD = PluginConfigOperatorOwnedField(
    field_name="profiles", entry_field="setup_principal"
)


IM_ACCOUNT_IDENTITY_FIELD = PluginConfigOperatorOwnedField(
    field_name="profiles", entry_field="account_identity"
)


class IMPluginConfig(BaseModel):
    """Every IM connection one owner holds.

    A submission and the persisted record are the same shape: what a submission
    may carry that a record may not is a credential as a value, and lifting it
    into the secret store is the editor's normalization, not a second model.
    """

    model_config = ConfigDict(frozen=True)

    profiles: tuple[IMPluginProfileConfig, ...] = ()


def missing_required_im_fields(
    contract: IMSetupContract,
    *,
    fields: Mapping[str, str],
    secret_refs: Mapping[str, object],
) -> tuple[str, ...]:
    """Name the required contract fields this connection has not supplied.

    A required field counts as supplied by a value or by a credential
    reference, because the reader that resolves references cannot tell the two
    apart. This is the only definition of a complete IM connection, so a
    stored record, a setup submission and an editor submission cannot disagree
    about what completeness means.
    """

    required = required_im_field_keys(contract)
    if (
        contract.platform == "email"
        and fields.get("sign_in_kind") == MICROSOFT_SIGN_IN_KIND
    ):
        required = (
            *(
                key
                for key in required
                if key not in ("username", "password", "smtp_host", "smtp_port")
            ),
            MICROSOFT_SIGN_IN_FIELD,
            MICROSOFT_REFRESH_FIELD,
        )
    return tuple(
        key
        for key in required
        if not str(fields.get(key, "")).strip() and not secret_refs.get(key)
    )


def required_im_field_keys(contract: IMSetupContract) -> tuple[str, ...]:
    """Name every field this provider's IM contract requires."""

    return tuple(field.key for field in contract.fields if field.required)


def resolve_im_profile(
    config_payload: Mapping[str, object],
    name: str,
    *,
    platform: str,
    context: str,
) -> dict[str, object]:
    """Flatten one persisted profile into what an adapter factory consumes.

    The persisted shape nests plain settings under `fields` and credentials
    under `secret_refs`; a factory reads one mapping keyed by field name, with a
    credential present as its reference. This is the only place that conversion
    happens, so the restored transport path and a connect call cannot disagree
    about what a profile means.

    ``platform`` is what lets an unmatched name state the call that would create
    the profile, so the failure is recoverable by its reader rather than only
    diagnosable.
    """

    config = IMPluginConfig.model_validate(dict(config_payload))
    matches = tuple(profile for profile in config.profiles if profile.name == name)
    if len(matches) != 1:
        raise ValueError(
            f"{context}: expected exactly one committed IM profile; "
            f"platform={platform!r} name={name!r} matches={len(matches)} "
            f"available={tuple(profile.name for profile in config.profiles)!r}; "
            f"create it from this Task with "
            f"{gateway_setup_begin_expression(platform, name, scope=OwnerScopeKind.CONTEXT)} and read "
            f'await man("{gateway_module(platform)}") for the fields that platform '
            f"requires"
        )
    profile = matches[0]
    resolved: dict[str, object] = dict(profile.fields)
    for field_name, reference in profile.secret_refs.items():
        resolved[field_name] = reference.model_dump(mode="json")
    return resolved


__all__ = [
    "IM_ACCOUNT_IDENTITY_FIELD",
    "IM_SETUP_PRINCIPAL_FIELD",
    "IMPluginConfig",
    "IMPluginProfileConfig",
    "IMProfileUpsertRequest",
    "missing_required_im_fields",
    "required_im_field_keys",
    "resolve_im_profile",
]


def resolve_im_profile_owner(
    sources: tuple[PluginConfigValueSource, ...], *, name: str
) -> IMProfileOwner:
    """Resolve the actual declaration owner of one effective profile entry."""
    matches = tuple(
        source
        for source in sources
        if source.field_name == "profiles" and source.entry_key == name
    )
    if len(matches) != 1:
        raise ValueError(
            f"IM profile requires exactly one declaration source; name={name!r} count={len(matches)}"
        )
    source = matches[0]
    if (
        source.owner_kind is OwnerScopeKind.CONTEXT
        and source.context_origin is not None
    ):
        return IMProfileOwner.context(source.context_origin.context_id)
    if source.owner_kind is OwnerScopeKind.INSTANCE and source.context_origin is None:
        return IMProfileOwner.instance()
    raise ValueError("IM profile declaration has no exact native owner provenance")


def profile_principal_value(
    profile: IMPluginProfileConfig,
    field: str,
    secrets: Mapping[str, str],
) -> str:
    """Resolve only a provider-declared public principal component transiently.

    A provider may extract a public account identifier from its credential
    format, but must never return the credential or hash it as an identity.
    """
    reference = profile.secret_refs.get(field)
    value = (
        secrets.get(reference.name)
        if reference is not None
        else profile.fields.get(field)
    )
    if not value:
        raise ValueError("Configured profile has no resolvable account principal")
    return value
