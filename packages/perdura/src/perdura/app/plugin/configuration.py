"""Plugin configuration application authority."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration import (
    PluginConfigCredential,
    PluginConfigCredentialReference,
    PluginConfigEntryRemoval,
    PluginConfigInheritanceUnit,
    PluginConfigNormalization,
    PluginConfigValueSource,
)
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
)
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.security import SecretArg, SecretBindingMetadata
from perdura.app.config.service import ConfigService
from perdura.app.messaging_credential_admission import (
    VerifiedMessagingProfile,
    messaging_credential_admissions,
    require_verified_profile_source,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime, ResolvedCatalogPackage
from perdura.app.plugin.command_keys import _derived_key, _json_object
from perdura.app.plugin.package import ManifestPluginPackage
from perdura.app.plugin_config_view import plugin_config_view
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginNotFoundError
from perdura.contracts.dashboard.plugins import (
    DashboardPluginConfigView,
    DashboardRefusedPluginConfigView,
)
from perdura.kernel.instance.plugin_commands import (
    CONFIGURE_INSTANCE_PLUGIN,
    ConfigureInstancePlugin,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.plugin_configuration import (
    PluginConfigurationLayer,
    ResolvedPluginConfiguration,
    ValidatedPluginConfig,
    identity_key_for_removal,
    is_string_keyed_mapping,
    resolve_plugin_configuration,
    validate_plugin_config_payload,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion
from perdura.primitive.secrets import SecretBackendKind
from pydantic import ValidationError

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases
    from perdura.app.settings_use_cases import SettingsUseCases


@dataclass
class _MessagePluginConfigService:
    """Transient provider adapter; persisted values still come only from Messages."""

    config: ConfigService
    settings: SettingsUseCases
    runtime: PluginCatalogRuntime
    registry: PluginRegistry
    plugin_name: str
    payload: dict[str, object]

    @property
    def instance_dir(self) -> Path:
        return self.config.instance_dir

    def _require_plugin_name(self, name: str) -> None:
        if name != self.plugin_name:
            raise ValueError(
                "Plugin config provider crossed its package boundary; "
                f"expected={self.plugin_name!r} actual={name!r}"
            )

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        self._require_plugin_name(name)
        return dict(self.payload)

    def read_secret_values(self) -> dict[str, str]:
        return self.settings.read_instance_secret_values(self.runtime)

    def resolve_secret_value(self, name: str) -> str | None:
        return self.settings.resolve_instance_secret(self.runtime, name)

    def require_plugin_registry(self) -> PluginRegistry:
        return self.registry

    def secret_backend_kind(self) -> SecretBackendKind:
        return self.config.secret_backend_kind()

    def secret_configured(self, name: str) -> bool:
        return any(
            item.name == name for item in self.runtime.state.settings.secret_bindings
        )


class InstancePluginConfigCommands:
    """Setup-safe Plugin config access with Instance Message as sole authority."""

    def __init__(self, registry: PluginRegistry, settings: SettingsUseCases) -> None:
        self._registry = registry
        # A submission may name a credential inline; storing it before the
        # Message is committed is what keeps it out of the log.
        self._settings = settings

    def read(
        self, runtime: PluginCatalogRuntime, plugin_name: str
    ) -> dict[str, object]:
        configured = runtime.state.plugins.config_for(PluginName(plugin_name))
        if configured is None or not isinstance(configured.values, dict):
            return {}
        return {str(key): value for key, value in configured.values.items()}

    async def write(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
        *,
        authenticated_profile: VerifiedMessagingProfile | None = None,
    ) -> None:
        name = PluginName(plugin_name)
        version = PluginVersion(plugin_version)
        binding = runtime.state.plugins.binding(name)
        if binding is None:
            raise ValueError(
                f"Plugin {plugin_name!r} must be bound before configuration"
            )
        if binding.version != version:
            raise ValueError(
                "Plugin configuration version does not match the exact Instance "
                f"binding; name={plugin_name!r} requested={version!r} "
                f"effective={binding.version!r}"
            )
        package = runtime.state.plugins.package(name, version)
        registered = self._registry.plugin_package(plugin_name, plugin_version)
        exact_package: ManifestPluginPackage | None = package or registered
        if exact_package is None:
            raise PluginNotFoundError(
                "Plugin Catalog package is absent; "
                f"name={plugin_name!r} version={plugin_version!r}"
            )
        provider_owner = instance_config_provider_owner(
            self._registry, binding.name, binding.version
        )
        messaging = any(
            spec.platform == plugin_name for spec in self._registry.list_gateway_specs()
        )
        declaring_owner = IMProfileOwner.instance()
        if messaging:
            require_verified_profile_source(
                authenticated_profile,
                platform=plugin_name,
                owner=declaring_owner,
                configuration=IMPluginConfig.model_validate(values),
            )
        payload = await _persist_lifted_credentials(
            runtime,
            registry=self._registry,
            settings=self._settings,
            package=exact_package,
            normalization=normalize_plugin_configuration(
                self._registry,
                exact_package,
                values,
                provider_owner=provider_owner,
            ),
            provider_owner=provider_owner,
            idempotency_key=idempotency_key,
            authenticated_profile=authenticated_profile,
        )
        command_id = derive_ingress_command_id(
            idempotency_key,
            CONFIGURE_INSTANCE_PLUGIN,
        )
        admissions = ()
        if messaging:
            original = next(
                (
                    item
                    for item in runtime.state.plugins.configurations
                    if item.name == name
                    and item.config.content_digest == binding.content_digest
                ),
                None,
            )
            admissions = messaging_credential_admissions(
                instance_id=LOCAL_INSTANCE_ID,
                platform=plugin_name,
                owner=declaring_owner,
                current=IMPluginConfig.model_validate(payload),
                original=IMPluginConfig()
                if original is None
                else IMPluginConfig.model_validate(original.config.values),
                original_admissions=()
                if original is None
                else original.credential_admissions,
                bindings={
                    str(item.name): (
                        SecretBindingMetadata(
                            name=item.name,
                            owner=declaring_owner,
                            binding_identity=item.binding_identity,
                        ),
                        item.revision,
                    )
                    for item in runtime.state.settings.secret_bindings
                },
                operator=True,
                authenticated_profile=authenticated_profile,
            )
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=CONFIGURE_INSTANCE_PLUGIN,
                data=ConfigureInstancePlugin(
                    name=name,
                    config=ValidatedPluginConfig(
                        content_digest=binding.content_digest,
                        values=payload,
                    ),
                    credential_admissions=admissions,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                ),
            )
        )


def _inherited_sources(
    resolved_config: ResolvedPluginConfiguration[OwnerScopeKind],
    owner_kind: OwnerScopeKind,
) -> tuple[PluginConfigValueSource, ...]:
    """Project the resolver's total record down to what this owner inherited.

    The resolver answers for every value; an owner already holds what it set
    itself in its own payload, so restating it here would be a second account
    of one fact.
    """

    return tuple(
        PluginConfigValueSource(
            field_name=source.field_name,
            entry_key=source.entry_key,
            owner_kind=source.origin,
        )
        for source in resolved_config.value_sources
        if source.origin is not owner_kind
    )


def _config_payload(config: ValidatedPluginConfig | None) -> dict[str, object]:
    if config is None or not isinstance(config.values, dict):
        return {}
    return {str(key): value for key, value in config.values.items()}


def require_removable_plugin_entries(
    removals: tuple[PluginConfigEntryRemoval, ...],
    *,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    local_values: Mapping[str, object],
    owner_kind: OwnerScopeKind,
    owner_id: str,
    name: PluginName,
) -> None:
    """Refuse a removal this owner cannot mean.

    A removal addresses an inherited entry by the identity its editor declared,
    so a field no unit declares has no entries to address. Removing an entry
    this same owner also declares states two opposite things about one entry.
    """

    for removal in removals:
        identity_key = identity_key_for_removal(removal, inheritance_units)
        declared_locally = tuple(
            entry
            for entry in _entry_list(local_values.get(removal.field_name))
            if entry.get(identity_key) == removal.entry_key
        )
        if declared_locally:
            raise ValueError(
                "PluginUseCases._submit_scoped_config: one owner cannot both "
                "declare an entry and state it does not apply; "
                f"owner_kind={owner_kind.value!r} owner_id={owner_id!r} "
                f"name={name!r} field_name={removal.field_name!r} "
                f"entry_key={removal.entry_key!r} identity_key={identity_key!r}"
            )


def _entry_list(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(entry for entry in value if is_string_keyed_mapping(entry))


def validate_agent_config_fields(
    package: ManifestPluginPackage,
    *,
    params: Mapping[str, object],
    secret_args: Mapping[str, SecretArg],
    shape_owned_by_provider: bool,
) -> None:
    """Reject a submission the package cannot describe.

    A field set is disjoint no matter who defines the shape. Which names are
    admissible is a different question, and a package that ships a config editor
    answers it in ``normalize`` — its structure is not enumerable as flat
    manifest fields, so checking against those would reject every valid
    submission it accepts.
    """

    overlap = tuple(sorted(set(params) & set(secret_args)))
    if overlap:
        raise ValueError(
            "Context Plugin configure field appears in both params and secret_args; "
            f"name={package.manifest.name!r} fields={overlap!r}"
        )
    if shape_owned_by_provider:
        return
    declared = {
        field.name
        for field in (
            *package.manifest.config.required,
            *package.manifest.config.optional,
        )
    }
    unknown_params = tuple(sorted(set(params) - declared))
    if unknown_params:
        raise ValueError(
            "Context Plugin configure params reference undeclared fields; "
            f"name={package.manifest.name!r} unknown={unknown_params!r}"
        )
    unknown_secret_args = tuple(sorted(set(secret_args) - declared))
    if unknown_secret_args:
        raise ValueError(
            "Context Plugin configure secret_args reference undeclared fields; "
            f"name={package.manifest.name!r} unknown={unknown_secret_args!r}"
        )


def _require_exact_config_binding(
    binding: PluginBinding,
    package: ResolvedCatalogPackage,
    *,
    operation: str,
) -> None:
    if (
        binding.version == package.version
        and binding.content_digest == package.content_digest
    ):
        return
    raise ValueError(
        f"{operation} route package does not match the effective binding; "
        f"name={package.name!r} requested_version={package.version!r} "
        f"requested_digest={package.content_digest!r} "
        f"effective_version={binding.version!r} "
        f"effective_digest={binding.content_digest!r}"
    )


def _require_config_anchored_to_package(
    configured: ValidatedPluginConfig | None,
    *,
    expected_digest: PluginContentDigest,
    operation: str,
) -> None:
    """Refuse configuration recorded against different package bytes."""

    if configured is None:
        return
    if configured.content_digest != expected_digest:
        raise ValueError(
            f"{operation} config does not match the exact package digest; "
            f"configured={configured.content_digest!r} expected={expected_digest!r}"
        )
    if not isinstance(configured.values, dict):
        raise ValueError(
            f"{operation} config values must be an object; "
            f"actual={type(configured.values).__name__!r}"
        )


def instance_config_provider_owner(
    registry: PluginRegistry,
    name: PluginName,
    version: PluginVersion,
) -> str | None:
    scoped_owner = PluginInstanceKey(
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id="instance",
        name=str(name),
        plugin_version=str(version),
    ).registry_key
    if registry.plugin_config_provider_for_owner(str(name), scoped_owner) is not None:
        return scoped_owner
    builtin = registry.plugin_package(str(name), str(version))
    if (
        builtin is not None
        and registry.has_owner(str(name))
        and registry.plugin_config_provider_for_owner(
            str(name),
            str(name),
        )
        is not None
    ):
        return str(name)
    return None


def reject_operator_owned_plugin_fields(
    registry: PluginRegistry,
    package: ManifestPluginPackage,
    *,
    params: Mapping[str, object],
    provider_owner: str | None,
) -> None:
    """Refuse an Agent-plane write that reaches a field the operator owns.

    The provider that normalizes a shape is the only place that knows which of
    its fields decide what a later permission resolves to, so it names them and
    this reads that declaration. Nothing here enumerates a package's fields.
    """

    if provider_owner is None:
        return
    provider = registry.plugin_config_provider_for_owner(
        package.manifest.name,
        provider_owner,
    )
    if provider is None:
        return
    refused = tuple(
        sorted(
            {
                owned.field_name
                if owned.entry_field is None
                else f"{owned.field_name}[].{owned.entry_field}"
                for owned in provider.operator_owned_fields()
                if owned.field_name in params
                and owned.carried_by(params[owned.field_name])
            }
        )
    )
    if not refused:
        return
    raise ValueError(
        "workspace.plugins.configure: these fields are owned by the operator and cannot be "
        "written from the Agent plane, because a permission granted over what "
        "they name would go on matching after this value changed; "
        f"name={package.manifest.name!r} fields={refused!r} "
        f"declared_by={type(provider).__qualname__!r}"
    )


def normalize_plugin_configuration(
    registry: PluginRegistry,
    package: ManifestPluginPackage,
    values: dict[str, object],
    *,
    provider_owner: str | None,
) -> PluginConfigNormalization:
    """Shape one config submission and lift any credential it supplied inline.

    A credential supplied inline is lifted out rather than shaped into the
    payload; the caller that owns a secret store persists it and the package
    names it afterwards. This function only validates and shapes.
    """
    provider = (
        None
        if provider_owner is None
        else registry.plugin_config_provider_for_owner(
            package.manifest.name,
            provider_owner,
        )
    )
    if provider is not None:
        return provider.normalize(
            manifest=package.manifest,
            values=values,
        )
    declared = {
        field.name
        for field in (
            *package.manifest.config.required,
            *package.manifest.config.optional,
        )
    }
    unknown = tuple(sorted(set(values) - declared))
    if unknown:
        raise ValueError(
            f"Plugin {package.manifest.name!r} config has unknown fields {unknown!r}"
        )
    return PluginConfigNormalization(payload=_json_object(dict(values)))


def plugin_configuration_refusal(
    registry: PluginRegistry,
    package: ManifestPluginPackage,
    config: ValidatedPluginConfig,
    *,
    provider_owner: str | None,
) -> str | None:
    """Why other content of one Builtin does not accept a saved configuration.

    None means that content accepts every saved value. A field it only adds is
    no reason to refuse; a saved value it would drop or change is.
    """

    name = package.manifest.name
    try:
        values = validate_plugin_config_payload(
            config.values, plugin_name=str(name), scope="saved"
        )
        normalized = normalize_plugin_configuration(
            registry, package, dict(values), provider_owner=provider_owner
        )
    except ValidationError as error:
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_url=False, include_input=False)
        )
    except (ValueError, LookupError, TypeError) as error:
        return str(error) or type(error).__name__
    if normalized.credentials:
        return "a saved value is a credential, which is stored as a secret"
    changed = tuple(_changed_values(values, normalized.payload, ""))
    if changed:
        return f"these saved values are not used any more: {', '.join(changed)}"
    return None


def refused_configuration_view(
    refusal: str, config: ValidatedPluginConfig
) -> DashboardRefusedPluginConfigView:
    return DashboardRefusedPluginConfigView(
        refusal=refusal, values=_json_object(_config_payload(config))
    )


def _changed_values(saved: object, accepted: object, path: str) -> Iterator[str]:
    """Name each saved value that differs in what the shipped content accepts."""

    if is_string_keyed_mapping(saved) and is_string_keyed_mapping(accepted):
        for key, value in saved.items():
            member = key if not path else f"{path}.{key}"
            if key in accepted:
                yield from _changed_values(value, accepted[key], member)
            elif value is not None:
                yield member
        return
    if (
        isinstance(saved, list | tuple)
        and isinstance(accepted, list | tuple)
        and len(saved) == len(accepted)
    ):
        for index, (value, other) in enumerate(zip(saved, accepted, strict=True)):
            yield from _changed_values(value, other, f"{path}[{index}]")
        return
    if saved != accepted:
        yield path


async def _persist_lifted_credentials(
    runtime: PluginCatalogRuntime,
    *,
    registry: PluginRegistry,
    settings: SettingsUseCases,
    package: ManifestPluginPackage,
    normalization: PluginConfigNormalization,
    provider_owner: str | None,
    idempotency_key: IdempotencyKey,
    authenticated_profile: VerifiedMessagingProfile | None = None,
) -> JsonObject:
    """Store each inline credential and let the package name it in the payload.

    Every secret-capable surface accepts plaintext; none of them persists it. A
    submission that supplied a credential as a value therefore reaches the secret
    store here, and the committed payload carries only the reference.
    """

    if not normalization.credentials:
        return normalization.payload
    provider = (
        None
        if provider_owner is None
        else registry.plugin_config_provider_for_owner(
            package.manifest.name,
            provider_owner,
        )
    )
    if provider is None:
        raise ValueError(
            "_persist_lifted_credentials: only a package config provider lifts a "
            "credential, so one must be resolvable to name it again; "
            f"name={package.manifest.name!r} scope=instance"
        )
    references: list[PluginConfigCredentialReference] = []
    for credential in normalization.credentials:
        secret_name = lifted_credential_secret_name(
            package.manifest.name,
            credential,
            scope=OwnerScopeKind.INSTANCE,
            setup=authenticated_profile,
            write_key=str(idempotency_key),
        )
        derived = _derived_key(
            idempotency_key,
            "lifted-credential:instance:"
            f"{credential.entry_name}:{credential.field_name}",
        )
        await settings.write_instance_secret(
            runtime,
            name=secret_name,
            plaintext=credential.plaintext,
            idempotency_key=derived,
        )
        references.append(
            PluginConfigCredentialReference(
                field_name=credential.field_name,
                entry_name=credential.entry_name,
                secret_name=secret_name,
            )
        )
    return provider.apply_credential_references(
        payload=normalization.payload,
        references=tuple(references),
    )


def plugin_credential_secret_name(
    plugin_name: str,
    *,
    entry_name: str,
    field_name: str,
    scope: OwnerScopeKind,
) -> str:
    return f"plugin.{plugin_name}.{scope.value}.{entry_name}.{field_name}"


def lifted_credential_secret_name(
    plugin_name: str,
    credential: PluginConfigCredential,
    *,
    scope: OwnerScopeKind,
    setup: VerifiedMessagingProfile | None,
    write_key: str,
) -> str:
    name = plugin_credential_secret_name(
        plugin_name,
        entry_name=credential.entry_name,
        field_name=credential.field_name,
        scope=scope,
    )
    if (
        plugin_name == "email"
        and credential.field_name in (MICROSOFT_SIGN_IN_FIELD, MICROSOFT_REFRESH_FIELD)
        and setup is not None
        and setup.profile_name == credential.entry_name
        and setup.authenticated_credential_fields == (MICROSOFT_SIGN_IN_FIELD,)
    ):
        # A new sign-in gets its own references, including on replay. A late
        # refresh from an earlier sign-in can only address that earlier grant.
        return (
            f"{name}.{derive_intent_digest('microsoft-mail-sign-in', write_key)[:24]}"
        )
    return name


async def config_view(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    plugin_name: str,
    plugin_version: str,
) -> DashboardPluginConfigView:
    name = PluginName(plugin_name)
    version = PluginVersion(plugin_version)
    package = self.require_catalog_package(runtime, name, version)
    binding = runtime.state.plugins.binding(name)
    if binding is not None:
        _require_exact_config_binding(
            binding,
            package,
            operation="PluginUseCases.config_view",
        )
    configured = runtime.state.plugins.config_for(name)
    _require_config_anchored_to_package(
        configured,
        expected_digest=package.content_digest,
        operation="PluginUseCases.config_view",
    )
    return _plugin_config_view(
        self,
        runtime,
        package=package,
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id=str(LOCAL_INSTANCE_ID),
        read_only=binding is None,
        local_config=configured,
        resolved_config=resolve_plugin_configuration(
            ()
            if configured is None
            else (
                PluginConfigurationLayer(
                    origin=OwnerScopeKind.INSTANCE, config=configured
                ),
            ),
            inheritance_units=_inheritance_units(self, plugin_name),
        ),
        provider_owner=(
            None
            if binding is None
            else instance_config_provider_owner(
                self._registry, binding.name, binding.version
            )
        ),
    )


def _inheritance_units(
    self: PluginUseCases,
    plugin_name: str,
) -> tuple[PluginConfigInheritanceUnit, ...]:
    return self._registry.plugin_config_inheritance_units(plugin_name)


def _plugin_config_view(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    package: ResolvedCatalogPackage,
    owner_kind: OwnerScopeKind,
    owner_id: str,
    read_only: bool,
    local_config: ValidatedPluginConfig | None,
    resolved_config: ResolvedPluginConfiguration[OwnerScopeKind],
    provider_owner: str | None,
) -> DashboardPluginConfigView:
    refused = runtime.state.plugins.refused_configuration(package.name)
    service = _MessagePluginConfigService(
        config=self._config,
        settings=self._settings,
        runtime=runtime,
        registry=self._registry,
        plugin_name=str(package.name),
        payload=_config_payload(resolved_config.config),
    )
    return plugin_config_view(
        manifest=package.manifest,
        registry=self._registry,
        service=service,
        owner_kind=owner_kind,
        owner_id=owner_id,
        provider_owner=provider_owner,
        read_only=read_only,
        local_config=local_config,
        inherited_sources=_inherited_sources(resolved_config, owner_kind),
        inheritance_units=_inheritance_units(self, str(package.name)),
        gateway_connections=tuple(
            row.model_dump(mode="python") for row in self.im_connections(runtime)
        ),
        refused_configuration=(
            None
            if refused is None
            else refused_configuration_view(refused.refusal, refused.config)
        ),
    )


async def write_instance_config(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    plugin_name: str,
    plugin_version: str,
    values: dict[str, object],
    idempotency_key: IdempotencyKey,
    *,
    authenticated_profile: VerifiedMessagingProfile | None = None,
) -> DashboardPluginConfigView:
    await self._instance_config.write(
        runtime,
        plugin_name,
        plugin_version,
        values,
        idempotency_key,
        authenticated_profile=authenticated_profile,
    )
    return await self.config_view(runtime, plugin_name, plugin_version)


def read_instance_config(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    plugin_name: str,
) -> dict[str, object]:
    """Read one instance Plugin config through the existing config authority."""

    return self._instance_config.read(runtime, plugin_name)
