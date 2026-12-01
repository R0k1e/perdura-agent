"""Pure IM editor projection over admitted Gateway metadata and stored values."""

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.json import is_string_object_dict
from perdura.abi.plugin.config_provider import (
    PluginConfigProvider,
)
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigOperatorOwnedField,
    PluginConfigSnapshot,
    PluginConfigState,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.gateway import (
    GatewaySpecSource,
    IMProfileStatus,
    IMSetupContract,
    im_profile_status,
)
from perdura.abi.plugin.gateway_catalog import get_im_setup_contract
from perdura.abi.plugin.im_profile import (
    IM_ACCOUNT_IDENTITY_FIELD,
    IM_SETUP_PRINCIPAL_FIELD,
    missing_required_im_fields,
    required_im_field_keys,
)
from perdura.abi.plugin.im_profile_projection import im_config_display_values
from perdura.abi.plugin.manifest import (
    PluginConfigField,
    PluginConfigSpec,
    PluginManifest,
)

IM_CONFIG_INHERITANCE_UNITS = (
    PluginConfigInheritanceUnit(field_name="profiles", identity_key="name"),
)
IM_CONFIG_OPERATOR_OWNED_FIELDS = (IM_SETUP_PRINCIPAL_FIELD, IM_ACCOUNT_IDENTITY_FIELD)


@dataclass(frozen=True)
class IMPluginConfigView(PluginConfigProvider):
    plugin_registry: GatewaySpecSource

    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return PluginConfigEditorKind.IM

    def inheritance_units(self) -> tuple[PluginConfigInheritanceUnit, ...]:
        """One connection is the unit, addressed by its name.

        A Context that configures `main` replaces the parent's `main` and leaves
        every other connection an operator configured reachable by name.
        """

        return IM_CONFIG_INHERITANCE_UNITS

    def operator_owned_fields(self) -> tuple[PluginConfigOperatorOwnedField, ...]:
        """Protect the Host's authenticated account and setup-person identities."""

        return IM_CONFIG_OPERATOR_OWNED_FIELDS

    def credential_fields(self) -> tuple[PluginConfigCredentialField, ...]:
        """Every field a provider's setup contract marks secret, on any platform.

        A connection keeps its credentials as references, which are withheld
        without a declaration; naming the contract's secret fields as well
        keeps a credential out of a read even where it sits beside the other
        fields as a plain value.
        """

        secret_keys = sorted(
            {
                field.key
                for spec in self.plugin_registry.list_gateway_specs()
                for field in get_im_setup_contract(
                    self.plugin_registry, spec.platform
                ).fields
                if field.secret
            }
        )
        return (
            PluginConfigCredentialField(field_name="profiles", member="secret_refs"),
            *(
                PluginConfigCredentialField(
                    field_name="profiles", member=f"fields.{key}"
                )
                for key in secret_keys
            ),
        )

    def config_schema(
        self,
        *,
        manifest: PluginManifest,
    ) -> PluginConfigSpec:
        contract = get_im_setup_contract(self.plugin_registry, manifest.name)
        required_field_names = frozenset(required_im_field_keys(contract))
        base_fields = (
            PluginConfigField(
                name="enabled",
                label="Enabled",
                description="Enable this IM connection for runtime use.",
                format="boolean",
                default="false",
                examples=(),
                docs_url="",
            ),
            PluginConfigField(
                name="name",
                label="Connection name",
                description="Stable IM connection name used by runtime bindings.",
                format="string",
                default="",
                examples=("work-feishu", "ops-telegram"),
                docs_url="",
            ),
        )
        contract_fields = tuple(
            PluginConfigField(
                name=field.key,
                label=field.label,
                description=field.helper,
                format="string",
                default="",
                examples=(),
                docs_url=field.source_url,
            )
            for field in contract.fields
        )
        required = tuple(
            field for field in contract_fields if field.name in required_field_names
        )
        optional = (
            *base_fields,
            *tuple(
                field
                for field in contract_fields
                if field.name not in required_field_names
            ),
        )
        return PluginConfigSpec(required=required, optional=tuple(optional))

    def snapshot(
        self,
        *,
        manifest: PluginManifest,
        service: PluginConfigService,
        gateway_connections: tuple[dict[str, object], ...] = (),
    ) -> PluginConfigSnapshot:
        stored_values = service.read_plugin_config_payload(manifest.name)
        values = self.read_values(
            manifest=manifest,
            stored_values=stored_values,
            service=service,
        )
        runtime_view = self.read_runtime_values(
            manifest=manifest,
            stored_values=stored_values,
            gateway_connections=gateway_connections,
        )
        config_state = self.config_state(
            manifest=manifest,
            stored_values=stored_values,
            service=service,
        )
        return PluginConfigSnapshot(
            plugin_name=manifest.name,
            values=values,
            runtime_view=runtime_view,
            config_schema=self.config_schema(manifest=manifest),
            config_state=config_state,
        )

    def read_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> dict[str, object]:
        del manifest, service
        return im_config_display_values(stored_values)

    def read_runtime_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        gateway_connections: tuple[dict[str, object], ...] = (),
    ) -> dict[str, object]:
        return _im_runtime_view_values(
            platform=manifest.name,
            stored_values=stored_values,
            gateway_connections=gateway_connections,
            contract=get_im_setup_contract(self.plugin_registry, manifest.name),
        )

    def config_state(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> PluginConfigState:
        del service
        contract = get_im_setup_contract(self.plugin_registry, manifest.name)
        profiles = _display_profiles(stored_values)
        missing = tuple(
            f"{profile['name']}.{key}"
            for profile in profiles
            if profile["enabled"]
            for key in _missing_required_fields(profile, contract)
        )
        if not profiles:
            return PluginConfigState.REQUIRED
        return PluginConfigState.READY if not missing else PluginConfigState.REQUIRED


def _display_profiles(
    stored_values: Mapping[str, object],
) -> tuple[dict[str, object], ...]:
    profiles = im_config_display_values(stored_values)["profiles"]
    if not isinstance(profiles, list):
        raise TypeError(
            "im.config_provider._display_profiles: the display projection "
            f"answers with a profile list; actual_type={type(profiles).__name__!r}"
        )
    return tuple(profile for profile in profiles if is_string_object_dict(profile))


def _profile_mapping(profile: Mapping[str, object], key: str) -> dict[str, str]:
    value = profile[key]
    if not is_string_object_dict(value):
        raise TypeError(
            "im.config_provider._profile_mapping: the display projection answers "
            f"with a string mapping; key={key!r} "
            f"actual_type={type(value).__name__!r}"
        )
    return {str(item_key): str(item) for item_key, item in value.items()}


def _im_runtime_connection_index(
    gateway_connections: tuple[dict[str, object], ...],
) -> dict[tuple[str, str], dict[str, object]]:
    index: dict[tuple[str, str], dict[str, object]] = {}
    for item in gateway_connections:
        platform = str(item.get("platform") or "")
        name = str(item.get("name") or "")
        if platform == "" or name == "":
            continue
        index[(platform, name)] = item
    return index


def _missing_required_fields(
    profile: Mapping[str, object],
    contract: IMSetupContract,
) -> tuple[str, ...]:
    """Name the required contract fields this stored profile has not supplied."""
    return missing_required_im_fields(
        contract,
        fields=_profile_mapping(profile, "fields"),
        secret_refs=_profile_mapping(profile, "secret_refs"),
    )


def _connection_status(
    runtime_row: dict[str, object],
    *,
    stored_profile: Mapping[str, object],
    contract: IMSetupContract,
    platform: str,
    profile_name: str,
) -> IMProfileStatus:
    """Report one stored profile's status from the host row, or from the profile.

    An owner-scoped configuration can declare a profile the instance-scoped
    connection projection does not carry, so an absent row is not a disagreement:
    it means no runtime has been observed for this profile, and the remaining
    question — whether it is even complete — is answerable from the profile.
    """
    if not runtime_row:
        return im_profile_status(
            failed=False,
            runtime_ready=False,
            configured=not _missing_required_fields(stored_profile, contract),
        )
    raw_status = runtime_row.get("status")
    if isinstance(raw_status, IMProfileStatus):
        return raw_status
    try:
        return IMProfileStatus(str(raw_status))
    except ValueError as exc:
        raise ValueError(
            "im.config_provider._im_runtime_view_values: IM "
            "connection row carries an unknown profile status; "
            f"platform={platform!r} name={profile_name!r} status={raw_status!r} "
            f"known={[member.value for member in IMProfileStatus]!r}"
        ) from exc


def _im_runtime_view_values(
    *,
    platform: str,
    stored_values: Mapping[str, object],
    gateway_connections: tuple[dict[str, object], ...],
    contract: IMSetupContract,
) -> dict[str, object]:
    runtime_index = _im_runtime_connection_index(gateway_connections)
    projected_profiles: list[dict[str, object]] = []
    for stored_profile in _display_profiles(stored_values):
        profile_name = str(stored_profile["name"])
        runtime_row = runtime_index.get((platform, profile_name), {})
        projected_profile = dict(stored_profile)
        projected_profile["connection_status"] = _connection_status(
            runtime_row,
            stored_profile=stored_profile,
            contract=contract,
            platform=platform,
            profile_name=profile_name,
        )
        projected_profile["connection_guide"] = str(runtime_row.get("guide") or "")
        # Capability is a fact of the platform, not of one connection: it is
        # read from the setup contract, the authority the Agent's
        # configured-profile listing reads, and no connection row states it.
        projected_profile["ingress_mechanisms"] = contract.ingress_mechanisms
        projected_profile["inbound_supported"] = contract.inbound_supported
        projected_profile["outbound_supported"] = contract.outbound_supported
        projected_profile["attachment_supported"] = contract.attachment_supported
        projected_profile["reply_addressable"] = contract.reply_addressable
        projected_profile["connection_failure_stage"] = str(
            runtime_row.get("failure_stage") or ""
        )
        projected_profile["connection_failure_type"] = str(
            runtime_row.get("last_error_type") or ""
        )
        projected_profile["connection_failure_message"] = str(
            runtime_row.get("last_error") or ""
        )
        projected_profiles.append(projected_profile)
    return {"profiles": projected_profiles}


__all__ = ["IM_CONFIG_INHERITANCE_UNITS", "IMPluginConfigView"]
