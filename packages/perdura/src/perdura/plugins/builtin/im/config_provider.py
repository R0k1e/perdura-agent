from collections.abc import Mapping

from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration import (
    PluginConfigCredential,
    PluginConfigCredentialReference,
    PluginConfigNormalization,
)
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
)
from perdura.abi.plugin.gateway_catalog import get_im_setup_contract
from perdura.abi.plugin.im_config_view import IMPluginConfigView
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    missing_required_im_fields,
    required_im_field_keys,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.security import OpaqueSecretRef
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class IMPluginConfigProvider(IMPluginConfigView):
    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        """Shape one IM submission, and refuse a half-filled connection.

        Every write to the IM configuration reaches this function — the
        setup service's profile writer and a direct `workspace.plugins.configure` submission
        alike — so requiring completeness here is what makes a stored connection
        always complete, whichever surface produced it.
        """

        patch = IMPluginConfig.model_validate(dict(values))
        contract = get_im_setup_contract(self.plugin_registry, manifest.name)
        normalized_profiles: list[dict[str, object]] = []
        credentials: list[PluginConfigCredential] = []
        for profile in patch.profiles:
            fields: dict[str, str] = {}
            excluded = ()
            if manifest.name == "email":
                excluded = (
                    ("username", "password")
                    if profile.fields.get("sign_in_kind") == MICROSOFT_SIGN_IN_KIND
                    else (MICROSOFT_SIGN_IN_FIELD, MICROSOFT_REFRESH_FIELD)
                )
            secret_refs = {
                key: reference.model_dump(mode="json")
                for key, reference in profile.secret_refs.items()
                if key not in excluded
            }
            supplied_credentials: dict[str, object] = {}
            for field in contract.fields:
                if field.key in excluded:
                    continue
                value = profile.fields.get(field.key, "").strip()
                if not value:
                    continue
                if field.secret:
                    # Supplying a credential as a value is allowed; persisting
                    # it here is not. It is lifted out for the caller that owns
                    # a secret store, and the payload names it afterwards.
                    credentials.append(
                        PluginConfigCredential(
                            field_name=field.key,
                            entry_name=profile.name,
                            plaintext=value,
                        )
                    )
                    supplied_credentials[field.key] = value
                    continue
                fields[field.key] = value
            missing = missing_required_im_fields(
                contract,
                fields=fields,
                secret_refs={**secret_refs, **supplied_credentials},
            )
            if missing:
                raise ValueError(
                    "IMPluginConfigProvider.normalize: an IM connection "
                    "is stored only when every required field is supplied; "
                    f"platform={manifest.name!r} name={profile.name!r} "
                    f"missing={list(missing)!r} "
                    f"required={list(required_im_field_keys(contract))!r} "
                    f"supplied={sorted((*fields, *secret_refs, *supplied_credentials))!r}"
                )
            normalized_profiles.append(
                {
                    "enabled": profile.enabled,
                    "name": profile.name,
                    "fields": fields,
                    "secret_refs": secret_refs,
                    "setup_principal": profile.setup_principal,
                    "account_identity": None
                    if profile.account_identity is None
                    else profile.account_identity.model_dump(mode="json"),
                }
            )
        return PluginConfigNormalization(
            payload={"profiles": normalized_profiles},
            credentials=tuple(credentials),
        )

    def apply_credential_references(
        self,
        *,
        payload: JsonObject,
        references: tuple[PluginConfigCredentialReference, ...],
    ) -> JsonObject:
        """Name each persisted credential inside the connection it belongs to."""

        config = IMPluginConfig.model_validate(dict(payload))
        by_entry: dict[str, dict[str, OpaqueSecretRef]] = {}
        for reference in references:
            by_entry.setdefault(reference.entry_name, {})[reference.field_name] = (
                OpaqueSecretRef(name=reference.secret_name)
            )
        named = IMPluginConfig(
            profiles=tuple(
                profile.model_copy(
                    update={
                        "secret_refs": {
                            **profile.secret_refs,
                            **by_entry.get(profile.name, {}),
                        }
                    }
                )
                for profile in config.profiles
            )
        )
        return _JSON_OBJECT.validate_python(named.model_dump(mode="json"))


__all__ = ["IMPluginConfigProvider"]
