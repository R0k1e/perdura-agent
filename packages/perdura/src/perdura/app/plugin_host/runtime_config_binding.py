"""Plugin-name binding for the typed runtime configuration capability."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigInheritanceUnit,
    PluginConfigValueSource,
)
from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    authenticated_setup_proof_holds,
)
from perdura.abi.plugin.gateway import GatewayProfile, IMAccountPermissionIdentity
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    IMPluginProfileConfig,
    resolve_im_profile,
    resolve_im_profile_owner,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind, PluginBinding
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionDeniedError,
)
from perdura.abi.plugin.runtime_settings import (
    RuntimeConfigSecretBindingMetadataPort,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    ConfigValueKind,
    SecretBindingMetadata,
    SecretResolverPort,
)
from perdura.app.secret_operations import (
    SecretOperationPort,
    effective_secret_bindings,
    resolve_context_secrets,
)
from perdura.app.secret_reads import released_read, with_secrets
from perdura.kernel.context.authorization import require_not_forbidden
from perdura.kernel.context.models import ContextPluginConfiguration
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.plugin_configuration import (
    PluginConfigurationLayer,
    PluginConfigurationValueSource,
    ResolvedPluginConfiguration,
    is_string_keyed_mapping,
    resolve_plugin_configuration,
    validate_plugin_config_payload,
)
from perdura.primitive.identities import ContextId, PluginName, SecretRevision
from pydantic import JsonValue, TypeAdapter

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry

_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


class RuntimeConfigPayloadSource(Protocol):
    def read_plugin_config_payload(self, name: str) -> dict[str, object]: ...

    def read_secret_values(self) -> dict[str, str]: ...


class InstanceRuntimeConfigState(Protocol):
    @property
    def state(self) -> InstanceRows: ...


def im_credential_fingerprint(
    profile: IMPluginProfileConfig, revisions: Mapping[str, str]
) -> str:
    """Name the credentials one IM profile would connect with.

    Only committed secret binding revisions and the account identity take
    part, so the result holds no secret value and changes exactly when a
    credential is replaced or the account changes.
    """

    identity = profile.account_identity
    return json.dumps(
        {
            "secrets": {
                field_name: revisions.get(reference.name, "")
                for field_name, reference in sorted(profile.secret_refs.items())
            },
            "account": None if identity is None else identity.model_dump(mode="json"),
        },
        sort_keys=True,
    )


class RuntimeConfigResolver(Protocol):
    async def __call__(self, plugin_name: str) -> ToolRuntimeConfigServicePort: ...


@dataclass(frozen=True)
class InstanceIMAdapterConfig:
    runtime: InstanceRuntimeConfigState
    resolver: SecretResolverPort

    @property
    def secret_resolver(self) -> SecretResolverPort:
        return self.resolver

    def restored_config(self, profile: GatewayProfile) -> dict[str, object]:
        return resolve_im_profile(
            self._committed_values(profile, caller="restored_config"),
            profile.connection_name,
            platform=profile.platform,
            context="InstanceIMAdapterConfig.restored_config",
        )

    def missing_configuration(self, profile: GatewayProfile) -> str | None:
        """Why this account has no configuration to connect with, or None.

        An account outlives its configuration when a person removes the
        connection, and when a release does not accept the saved values.
        """

        plugins = self.runtime.state.plugins
        name = PluginName(profile.platform)
        refused = plugins.refused_configuration(name)
        if refused is not None:
            return (
                "This version does not accept the saved configuration of "
                f"{profile.platform}; configure it again: {refused.refusal}"
            )
        committed = plugins.config_for(name)
        if committed is not None and any(
            item.name == profile.connection_name
            for item in IMPluginConfig.model_validate(committed.values).profiles
        ):
            return None
        return (
            f"The {profile.platform} account {profile.connection_name} is not "
            "configured; configure it again"
        )

    def prohibition(self, profile: GatewayProfile) -> str | None:
        """None: an Instance account serves every Context, so no rule stops it."""

        del profile
        return None

    def is_profile_enabled(self, profile: GatewayProfile) -> bool:
        return self._selected_profile(profile, caller="is_profile_enabled").enabled

    def account_identity(
        self, profile: GatewayProfile
    ) -> IMAccountPermissionIdentity | None:
        return self._selected_profile(
            profile, caller="account_identity"
        ).account_identity

    def credential_fingerprint(self, profile: GatewayProfile) -> str:
        return im_credential_fingerprint(
            self._selected_profile(profile, caller="credential_fingerprint"),
            {
                str(item.name): f"{item.binding_identity}:{item.revision}"
                for item in self.runtime.state.settings.secret_bindings
            },
        )

    def _committed_values(
        self, profile: GatewayProfile, *, caller: str
    ) -> dict[str, object]:
        committed = self.runtime.state.plugins.config_for(PluginName(profile.platform))
        if committed is None:
            raise ValueError(
                f"InstanceIMAdapterConfig.{caller}: committed Plugin "
                f"configuration is missing; platform={profile.platform!r} "
                f"profile={profile.connection_name!r}"
            )
        return validate_plugin_config_payload(
            committed.values,
            plugin_name=profile.platform,
            scope="instance",
        )

    def _selected_profile(
        self, profile: GatewayProfile, *, caller: str
    ) -> IMPluginProfileConfig:
        config = IMPluginConfig.model_validate(
            self._committed_values(profile, caller=caller)
        )
        matches = tuple(
            item for item in config.profiles if item.name == profile.connection_name
        )
        if len(matches) != 1:
            raise ValueError(
                f"InstanceIMAdapterConfig.{caller}: expected one committed "
                f"profile; platform={profile.platform!r} "
                f"profile={profile.connection_name!r} matches={len(matches)}"
            )
        return matches[0]


@dataclass(frozen=True)
class ContextIMAdapterConfig:
    """Read an admitted Context configuration through the canonical merge authority."""

    configuration: ResolvedContext
    resolver: SecretResolverPort
    owner: IMProfileOwner
    inheritance_units: Callable[[str], tuple[PluginConfigInheritanceUnit, ...]]
    lineage: Callable[[], ContextLineage]

    @property
    def secret_resolver(self) -> SecretResolverPort:
        return self.resolver

    def _values(self, platform: str) -> dict[str, object]:
        if (
            self.owner.scope is not OwnerScopeKind.CONTEXT
            or self.owner.owner_id != self.configuration.lineage[-1].context_id
        ):
            raise ValueError("IM configuration does not belong to this Context owner")
        effective = effective_context_plugin_configuration(
            self.configuration,
            PluginName(platform),
            inheritance_units=self.inheritance_units(platform),
        )
        if effective.config is None:
            raise ValueError("Context IM profile has no admitted configuration")
        return validate_plugin_config_payload(
            effective.config.values, plugin_name=platform, scope="context"
        )

    def restored_config(self, profile: GatewayProfile) -> dict[str, object]:
        return resolve_im_profile(
            self._values(profile.platform),
            profile.connection_name,
            platform=profile.platform,
            context="ContextIMAdapterConfig.restored_config",
        )

    def missing_configuration(self, profile: GatewayProfile) -> str | None:
        """None: a Context account is connected from its resolved configuration."""

        del profile
        return None

    def prohibition(self, profile: GatewayProfile) -> str | None:
        """What a rule stored by now says against connecting this account."""

        selected = self._selected_profile(profile)
        bindings = context_secret_bindings(self.configuration)
        identity = selected.account_identity
        account = (
            ()
            if identity is None
            else (
                MessagingAccountPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    owner=profile.owner,
                    platform=profile.platform,
                    profile_name=profile.connection_name,
                    account_identity=identity.principal,
                    service_identity=identity.service,
                ),
            )
        )
        try:
            require_not_forbidden(
                self.lineage(),
                *account,
                *(
                    secret_binding_object(LOCAL_INSTANCE_ID, bindings[item.name])
                    for item in selected.secret_refs.values()
                    if item.name in bindings
                ),
            )
        except PermissionDeniedError as error:
            return error.refusal
        return None

    def is_profile_enabled(self, profile: GatewayProfile) -> bool:
        return self._selected_profile(profile).enabled

    def account_identity(
        self, profile: GatewayProfile
    ) -> IMAccountPermissionIdentity | None:
        return self._selected_profile(profile).account_identity

    def credential_fingerprint(self, profile: GatewayProfile) -> str:
        return im_credential_fingerprint(
            self._selected_profile(profile),
            {
                name: f"{key.owner_id}:{revision}"
                for name, (key, revision) in effective_secret_bindings(
                    self.configuration
                ).items()
            },
        )

    def _selected_profile(self, profile: GatewayProfile) -> IMPluginProfileConfig:
        configuration = IMPluginConfig.model_validate(self._values(profile.platform))
        matches = tuple(
            item
            for item in configuration.profiles
            if item.name == profile.connection_name
        )
        if len(matches) != 1:
            raise ValueError(
                "Context IM profile must select one canonical configuration entry"
            )
        return matches[0]


@dataclass(frozen=True)
class ProjectedRuntimeConfigService(ToolRuntimeConfigServicePort):
    payload: dict[str, object]
    secret_value_reader: Callable[[], dict[str, str]] = field(repr=False)
    value_sources: tuple[PluginConfigValueSource, ...] = ()
    secret_bindings: Mapping[str, SecretBindingMetadata] = field(default_factory=dict)
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()

    def read_plugin_config_payload(self, name: str | None = None) -> dict[str, object]:
        del name
        return dict(self.payload)

    def read_secret_values(self) -> dict[str, str]:
        return dict(released_read(self.secret_value_reader))

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return dict(self.secret_bindings)

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return self.value_sources


@dataclass(frozen=True)
class PluginRuntimeConfigBinding(ToolRuntimeConfigServicePort):
    source: RuntimeConfigPayloadSource
    plugin_name: str

    def read_plugin_config_payload(
        self,
        name: str | None = None,
    ) -> dict[str, object]:
        del name
        normalized_name = self.plugin_name.strip()
        if not normalized_name:
            raise ValueError(
                "PluginRuntimeConfigBinding requires a non-empty plugin name"
            )
        return self.source.read_plugin_config_payload(normalized_name)

    def read_secret_values(self) -> dict[str, str]:
        return released_read(self.source.read_secret_values)

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        if not isinstance(self.source, RuntimeConfigSecretBindingMetadataPort):
            raise TypeError("Runtime configuration has no secret binding provenance")
        return self.source.read_secret_bindings()


def context_secret_bindings(
    configuration: ResolvedContext,
) -> dict[str, SecretBindingMetadata]:
    """Every secret binding this Context sees, with the Context that declares it."""

    return {
        str(item.name): SecretBindingMetadata(
            name=item.name,
            owner=IMProfileOwner.context(item.origin.context_id),
            binding_identity=item.binding.binding_identity,
        )
        for item in configuration.secrets
        if item.binding is not None
    }


def opaque_secret_names(value: object) -> frozenset[str]:
    """Collect declared opaque secret names from a validated Plugin payload."""

    names: set[str] = set()
    if is_string_keyed_mapping(value):
        kind = value.get("kind")
        name = value.get("name")
        if (
            kind == ConfigValueKind.OPAQUE_SECRET_REF.value
            and isinstance(name, str)
            and name
        ):
            names.add(name)
        for item in value.values():
            names.update(opaque_secret_names(item))
    if isinstance(value, (list, tuple)):
        for item in value:
            names.update(opaque_secret_names(item))
    return frozenset(names)


def context_plugin_configuration_layers(
    configuration: ResolvedContext,
    name: PluginName,
) -> tuple[PluginConfigurationLayer[ContextRevision], ...]:
    """Select the exact digest-matching configuration layers once."""

    selected = next((item for item in configuration.plugins if item.name == name), None)
    if selected is None or selected.binding is None:
        return ()
    digest = selected.binding.content_digest
    return tuple(
        PluginConfigurationLayer(origin=scope.origin, config=item.config)
        for scope in configuration.configuration_scopes
        for item in scope.configurations
        if item.name == name and item.config.content_digest == digest
    )


def effective_context_plugin_configuration(
    configuration: ResolvedContext,
    name: PluginName,
    *,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> ResolvedPluginConfiguration[ContextRevision | OwnerScopeKind]:
    """Merge the Instance default and then each Context scope from root to leaf."""
    selected = next((item for item in configuration.plugins if item.name == name), None)
    if selected is None or selected.binding is None:
        raise ValueError("Plugin configuration requires an effective Context binding")
    return resolve_plugin_configuration(
        (
            *(
                PluginConfigurationLayer[ContextRevision | OwnerScopeKind](
                    origin=OwnerScopeKind.INSTANCE, config=item.config
                )
                for item in configuration.instance_configurations
                if item.name == name
                and item.config.content_digest == selected.binding.content_digest
            ),
            *(
                PluginConfigurationLayer[ContextRevision | OwnerScopeKind](
                    origin=layer.origin, config=layer.config
                )
                for layer in context_plugin_configuration_layers(configuration, name)
            ),
        ),
        inheritance_units=inheritance_units,
    )


def plugin_config_value_source(
    source: PluginConfigurationValueSource[ContextRevision | OwnerScopeKind],
) -> PluginConfigValueSource:
    """State who supplied one effective value in the public vocabulary."""
    return PluginConfigValueSource(
        field_name=source.field_name,
        entry_key=source.entry_key,
        owner_kind=(
            OwnerScopeKind.INSTANCE
            if source.origin is OwnerScopeKind.INSTANCE
            else OwnerScopeKind.CONTEXT
        ),
        context_origin=(
            None if isinstance(source.origin, OwnerScopeKind) else source.origin
        ),
    )


def project_context_im_profiles(
    configuration: ResolvedContext,
    *,
    registry: PluginRegistry,
    secret_backend: SecretOperationPort,
    plugin_name: PluginName | None = None,
) -> tuple[tuple[IMProfileOwner, PluginName, IMPluginProfileConfig], ...]:
    """Select transport ownership from the same exact Context runtime config."""

    profiles: list[tuple[IMProfileOwner, PluginName, IMPluginProfileConfig]] = []
    for spec in registry.list_gateway_specs():
        name = PluginName(spec.platform)
        if plugin_name is not None and name != plugin_name:
            continue
        selected = next(
            (item for item in configuration.plugins if item.name == name), None
        )
        if selected is None or selected.binding is None:
            continue
        projected = project_context_runtime_config(
            name,
            configuration=configuration,
            registry=registry,
            secret_backend=secret_backend,
        )
        values = IMPluginConfig.model_validate(projected.read_plugin_config_payload())
        for profile in values.profiles:
            owner = resolve_im_profile_owner(projected.value_sources, name=profile.name)
            profiles.append((owner, name, profile))
    return tuple(profiles)


@dataclass(frozen=True)
class DisclosedConfigValue:
    """One configuration value as a read gives it.

    `withheld` says the whole value is not given and `value` is then absent.
    `withheld_members` names, by dotted path, the members left out of a value
    that is otherwise given.
    """

    value: JsonValue | None
    withheld: bool
    withheld_members: tuple[str, ...]


def _is_secret_reference(value: object) -> bool:
    return (
        is_string_keyed_mapping(value)
        and value.get("kind") == ConfigValueKind.OPAQUE_SECRET_REF.value
    )


def _without_secret_material(
    value: object, path: str, declared: frozenset[str], withheld: list[str]
) -> JsonValue:
    """Copy one value, leaving out every declared member and secret reference."""

    if is_string_keyed_mapping(value):
        kept: dict[str, JsonValue] = {}
        for key, member in value.items():
            member_path = key if not path else f"{path}.{key}"
            if member_path in declared or _is_secret_reference(member):
                withheld.append(member_path)
                continue
            kept[key] = _without_secret_material(
                member, member_path, declared, withheld
            )
        return kept
    if isinstance(value, (list, tuple)):
        items: list[JsonValue] = []
        for index, item in enumerate(value):
            item_path = f"{path}[{index}]"
            if _is_secret_reference(item):
                withheld.append(item_path)
                continue
            items.append(_without_secret_material(item, item_path, declared, withheld))
        return items
    return _JSON_VALUE.validate_python(value)


def disclose_config_value(
    field_name: str,
    value: object,
    *,
    credential_fields: tuple[PluginConfigCredentialField, ...],
) -> DisclosedConfigValue:
    """Give one resolved configuration value, without its secret material.

    The one rule for what a read of a Plugin's configuration returns: a value
    stored as a secret reference and a value its editor declared
    credential-bearing are never given, and every other value is.
    """

    declared = tuple(
        item for item in credential_fields if item.field_name == field_name
    )
    if any(item.member is None for item in declared) or _is_secret_reference(value):
        return DisclosedConfigValue(value=None, withheld=True, withheld_members=())
    withheld_members: list[str] = []
    given = _without_secret_material(
        value,
        "",
        frozenset(item.member for item in declared if item.member is not None),
        withheld_members,
    )
    return DisclosedConfigValue(
        value=given,
        withheld=False,
        withheld_members=tuple(withheld_members),
    )


def project_context_runtime_config(
    name: PluginName,
    *,
    configuration: ResolvedContext,
    registry: PluginRegistry,
    secret_backend: SecretOperationPort,
    lineage: Callable[[], ContextLineage] | None = None,
) -> ProjectedRuntimeConfigService:
    """Project the selected declarations and secret revisions with their exact Plugin.

    ``lineage`` reads the Context as it is when a value is asked for: a stored
    rule may forbid the value by then. Without it no value is given.
    """
    effective = effective_context_plugin_configuration(
        configuration,
        name,
        inheritance_units=registry.plugin_config_inheritance_units(str(name)),
    )
    binding = _runtime_plugin_binding(name, configuration)
    if binding is None:
        raise ValueError("Plugin configuration requires an exact selected binding")
    package = registry.plugin_package(str(name), str(binding.version))
    if package is None or package.content_digest != binding.content_digest:
        raise ValueError("Plugin configuration requires its exact admitted package")
    declared_names = frozenset(
        field.name
        for field in (
            *package.manifest.config.required,
            *package.manifest.config.optional,
        )
    )
    payload = (
        {}
        if effective.config is None
        else validate_plugin_config_payload(
            effective.config.values, plugin_name=str(name), scope="context"
        )
    )
    required_names = opaque_secret_names(payload) | declared_names
    # Argument-level SecretRefs can name any visible Context binding, not
    # only dependencies declared in this Plugin's configuration. This is
    # lineage metadata; the value reader keeps its narrower selection.
    secret_bindings = context_secret_bindings(configuration)

    def secret_values() -> dict[str, str]:
        names = required_names & secret_bindings.keys()
        if not names:
            return {}
        if lineage is None:
            raise PermissionError("This configuration was read without its secrets")
        require_not_forbidden(
            lineage(),
            *(
                secret_binding_object(LOCAL_INSTANCE_ID, secret_bindings[name])
                for name in sorted(names)
            ),
        )
        return resolve_context_secrets(
            backend=secret_backend, configuration=configuration, names=names
        )

    return ProjectedRuntimeConfigService(
        payload=payload,
        secret_value_reader=secret_values,
        value_sources=tuple(
            plugin_config_value_source(item) for item in effective.value_sources
        ),
        secret_bindings=secret_bindings,
        credential_admissions=_current_authenticated_setup_admissions(
            name, configuration
        ),
    )


async def with_values_at_hand(
    config: ProjectedRuntimeConfigService,
) -> ProjectedRuntimeConfigService:
    """The configuration of one call, for code that cannot wait for a value."""

    try:
        values = await with_secrets(config.read_secret_values)
    except PermissionError:
        # The rule that forbids them says so to whoever reads them.
        return config
    return replace(config, secret_value_reader=lambda: values)


def _runtime_plugin_binding(
    name: PluginName, configuration: ResolvedContext
) -> PluginBinding | None:
    return next(
        (item.binding for item in configuration.plugins if item.name == name), None
    )


def _current_authenticated_setup_admissions(
    name: PluginName, configuration: ResolvedContext
) -> tuple[MessagingCredentialAdmission, ...]:
    """Leaf authenticated-setup proof only. Bytes and operator writes are not proof."""

    if not configuration.lineage:
        return ()
    leaf = configuration.lineage[-1]
    scope = next(
        (
            item
            for item in configuration.configuration_scopes
            if item.origin.context_id == leaf.context_id
        ),
        None,
    )
    if scope is None:
        return ()
    plugin = next(
        (item for item in scope.configurations if item.name == name),
        None,
    )
    if plugin is None:
        return ()
    revisions = {
        str(item.name): item.binding.revision
        for item in configuration.secrets
        if item.binding is not None and item.origin.context_id == leaf.context_id
    }
    return tuple(
        admission
        for admission in plugin.credential_admissions
        if _admission_is_current_setup(
            admission,
            leaf_id=leaf.context_id,
            revisions=revisions,
            profile=_selected_account_profile(plugin, admission.account),
        )
    )


def _selected_account_profile(
    plugin: ContextPluginConfiguration,
    account: MessagingAccountPermissionObject,
) -> IMPluginProfileConfig | None:
    try:
        parsed = IMPluginConfig.model_validate(plugin.config.values)
    except ValueError:
        return None
    return next(
        (
            profile
            for profile in parsed.profiles
            if profile.enabled and profile.name == account.profile_name
        ),
        None,
    )


def _admission_is_current_setup(
    admission: MessagingCredentialAdmission,
    *,
    leaf_id: ContextId,
    revisions: Mapping[str, SecretRevision],
    profile: IMPluginProfileConfig | None,
) -> bool:
    return authenticated_setup_proof_holds(
        account=admission.account,
        profile=profile,
        admission=admission,
        owner_context_id=str(leaf_id),
        current_revisions=revisions,
    )


__all__ = [
    "ContextIMAdapterConfig",
    "DisclosedConfigValue",
    "InstanceIMAdapterConfig",
    "PluginRuntimeConfigBinding",
    "ProjectedRuntimeConfigService",
    "RuntimeConfigPayloadSource",
    "RuntimeConfigResolver",
    "disclose_config_value",
    "effective_context_plugin_configuration",
    "opaque_secret_names",
    "plugin_config_value_source",
    "project_context_runtime_config",
]
