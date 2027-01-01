"""One coherent ancestry traversal for declarations and their provenance."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar, NewType, Self

from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextPluginConfiguration, ContextRecord
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.plugins import InstancePluginConfiguration
from perdura.kernel.instance.settings_models import (
    InstanceSecretBinding,
    ResolvedSettings,
)
from perdura.primitive.identities import ContextId, PluginName, SecretName
from pydantic import BaseModel, ConfigDict, TypeAdapter, model_validator

_EMPTY_SETTINGS = ExecutionSettings()


class ContextLineage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    nodes: tuple[ContextRecord, ...]
    # The Host's sandbox, approval policy, network switch and always-allow
    # list. The Host states them on every lineage it reads. A lineage built
    # without a Host uses workspace-write, on-request and network on.
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = ()
    # What a person allowed the last Context of the lineage for its task, read
    # from its row with the lineage. No parent's grant counts for a child.
    workspace_grants: tuple[AlwaysAllowEntry, ...] = ()
    instance_private_root: str | None = None
    protected_read_roots: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _require_complete_lineage(self) -> Self:
        if not self.nodes:
            raise ValueError("Context lineage requires a root")
        identities = tuple(node.context_id for node in self.nodes)
        if len(identities) != len(frozenset(identities)):
            raise ValueError("Context lineage identities must be unique")
        if self.nodes[0].parent_context_id is not None:
            raise ValueError("Context lineage must start at its root")
        for parent, child in zip(self.nodes, self.nodes[1:], strict=False):
            if child.parent_context_id != parent.context_id:
                raise ValueError("Context lineage must contain every parent in order")
        return self

    @property
    def revisions(self) -> tuple[ContextRevision, ...]:
        return tuple(
            ContextRevision(context_id=node.context_id, revision=node.revision)
            for node in self.nodes
        )


class ResolvedPlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    binding: PluginBinding | None
    origin: ContextRevision


class ResolvedSecret(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    binding: InstanceSecretBinding | None
    origin: ContextRevision


class SettingOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    scope: OwnerScopeKind | None
    origin: ContextRevision | None


_SETTING_ORIGINS = TypeAdapter(tuple[SettingOrigin, ...])

# A frozen Run persisted before one of these settings existed has neither the
# value nor its origin. Admit the unset default. A snapshot that still records
# the value and is only missing the origin is damaged evidence and is not
# repaired.
_ADMITTED_MISSING_SETTINGS = (
    "subagents_enabled",
    "operation_timeout",
    "progress_reminder",
)
# Settings added after stores were written whose unset value is None. While
# one is unset it is left out of the body a configuration is addressed by.
_UNSET_LATER_SETTINGS = frozenset({"operation_timeout", "progress_reminder"})


def _admit_missing_later_settings(value: object) -> object:
    if not isinstance(value, dict):
        return value
    settings = value.get("settings")
    raw_origins = value.get("setting_origins")
    if not isinstance(settings, dict) or not isinstance(raw_origins, (list, tuple)):
        return value
    named = {
        item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
        for item in raw_origins
    }
    missing = tuple(
        name
        for name in _ADMITTED_MISSING_SETTINGS
        if name not in settings and name not in named
    )
    if not missing:
        return value
    admitted = dict(value)
    admitted["setting_origins"] = (
        *raw_origins,
        *({"name": name, "scope": None, "origin": None} for name in missing),
    )
    return admitted


class ResolvedPermissionDeclarations(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    origin: ContextRevision
    permissions: PermissionConfiguration


class ContextConfigurationScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    origin: ContextRevision
    configurations: tuple[ContextPluginConfiguration, ...]


class ResolvedContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # False for one that stands for a stored configuration nobody has read.
    is_read: ClassVar[bool] = True

    lineage: tuple[ContextRevision, ...]
    # The resolved Context's own recorded layer, the role every catalog
    # availability condition reads.
    layer: AgentRole
    # The lineage node that recorded itself a workspace; None in Personal.
    workspace_id: ContextId | None
    settings: ExecutionSettings
    setting_origins: tuple[SettingOrigin, ...]
    plugins: tuple[ResolvedPlugin, ...]
    secrets: tuple[ResolvedSecret, ...]
    permission_scopes: tuple[ResolvedPermissionDeclarations, ...]
    configuration_scopes: tuple[ContextConfigurationScope, ...]
    # The Instance Plugin configurations this resolution read as defaults, the
    # layer under every Context scope. A Run keeps what its admission read.
    instance_configurations: tuple[InstancePluginConfiguration, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_security_origins(cls, value: object) -> object:
        """Keep a frozen Run's provenance paired with its legacy controls.

        ExecutionSettings converts the recorded values. This conversion reads
        only that same snapshot, never the Host's current defaults or grants.
        """
        value = _admit_missing_later_settings(value)
        if not isinstance(value, dict):
            return value
        settings = value.get("settings")
        if not isinstance(settings, dict) or not any(
            name in settings for name in ("sandbox_mode", "access_level")
        ):
            return value
        origins = _SETTING_ORIGINS.validate_python(value.get("setting_origins"))
        names = tuple(item.name for item in origins)
        legacy_names = (
            set(ExecutionSettings.model_fields) - {"sandbox", "approval", "network"}
        ) | {"sandbox_mode", "access_level"}
        if len(set(names)) != len(names) or set(names) != legacy_names | (
            {"network"} if "network" in settings else set()
        ):
            # Let the ordinary complete-provenance validator reject malformed
            # evidence; a missing source is not a newly introduced default.
            return value
        by_name = {item.name: item for item in origins}
        mode = settings.get("sandbox_mode")
        level = settings.get("access_level")
        sandbox_source = (
            "sandbox_mode"
            if mode in ("unsandboxed", "dangerous_skip")
            else "access_level"
            if level is not None
            else "sandbox_mode"
            if mode is not None
            else None
        )

        def renamed(name: str, source: str | None) -> SettingOrigin:
            if source is None:
                return SettingOrigin(name=name, scope=None, origin=None)
            return by_name[source].model_copy(update={"name": name})

        migrated = dict(value)
        migrated["setting_origins"] = (
            *(
                item
                for item in origins
                if item.name not in {"sandbox_mode", "access_level", "network"}
            ),
            renamed("sandbox", sandbox_source),
            renamed("approval", "sandbox_mode" if mode == "dangerous_skip" else None),
            renamed("network", "network" if "network" in settings else None),
        )
        return migrated

    @model_validator(mode="after")
    def _require_complete_provenance(self) -> Self:
        if not self.is_read:
            return self
        if not self.lineage or len({item.context_id for item in self.lineage}) != len(
            self.lineage
        ):
            raise ValueError("Resolved Context requires a unique complete lineage")
        if tuple(item.origin for item in self.permission_scopes) != self.lineage:
            raise ValueError("Permission evidence must include every lineage revision")
        if tuple(item.origin for item in self.configuration_scopes) != self.lineage:
            raise ValueError(
                "Configuration evidence must include every lineage revision"
            )
        # A Context opens with several configurations, so each origin is looked up
        # by its two values, not compared as a model.
        members = {(item.context_id, item.revision) for item in self.lineage}
        names = tuple(item.name for item in self.setting_origins)
        if len(set(names)) != len(names) or set(names) != set(
            ExecutionSettings.model_fields
        ):
            raise ValueError("Every resolved setting requires exactly one origin")
        if any(
            item.origin is not None
            and (item.origin.context_id, item.origin.revision) not in members
            for item in self.setting_origins
        ):
            raise ValueError("Setting provenance is outside the resolved lineage")
        if any(
            (item.scope is OwnerScopeKind.CONTEXT) != (item.origin is not None)
            for item in self.setting_origins
        ):
            raise ValueError("Context setting provenance requires its exact revision")
        for label, selections in (("Plugin", self.plugins), ("Secret", self.secrets)):
            if len({item.name for item in selections}) != len(selections):
                raise ValueError(f"Resolved {label} names must be unique")
            if any(
                (item.origin.context_id, item.origin.revision) not in members
                or (item.binding is not None and item.binding.name != item.name)
                for item in selections
            ):
                raise ValueError(
                    f"Resolved {label} provenance or binding name is invalid"
                )
        return self

    def origin_for(self, name: str) -> ContextRevision | None:
        return self.setting_origin_for(name).origin

    def scope_for(self, name: str) -> OwnerScopeKind | None:
        return self.setting_origin_for(name).scope

    def setting_origin_for(self, name: str) -> SettingOrigin:
        reading = next(
            (item for item in self.setting_origins if item.name == name), None
        )
        if reading is None:
            raise LookupError(f"Unknown execution setting: {name}")
        return reading


# A configuration whose Plugin view the Host built. Only the reads that build one
# answer with it, and only it can be looked up, so the type checker refuses a
# lookup of a configuration that was merely resolved.
BuiltContext = NewType("BuiltContext", ResolvedContext)


def with_builtin_bindings(
    configuration: ResolvedContext,
    *,
    replacements: Mapping[PluginBinding, PluginBinding],
    released: frozenset[PluginName],
    refused: frozenset[PluginName] = frozenset(),
) -> ResolvedContext:
    """`configuration` with some Builtin bindings replaced or released.

    A saved Plugin configuration names the package digest it was validated
    for, so each one validated for a replaced binding follows the new digest.
    One the new content does not accept, named in `refused`, keeps its digest
    and is therefore not in effect.
    """

    digests = {
        (old.name, old.content_digest): new.content_digest
        for old, new in replacements.items()
        if old.name not in refused
    }

    def followed[
        ConfigurationT: (
            ContextPluginConfiguration,
            InstancePluginConfiguration,
        )
    ](item: ConfigurationT) -> ConfigurationT:
        digest = digests.get((item.name, item.config.content_digest))
        if digest is None:
            return item
        config = item.config.model_copy(update={"content_digest": digest})
        return item.model_copy(update={"config": config})

    return ResolvedContext.model_validate(
        configuration.model_copy(
            update={
                "plugins": tuple(
                    item.model_copy(
                        update={
                            "binding": None
                            if item.name in released
                            else replacements.get(item.binding, item.binding)
                        }
                    )
                    if item.binding is not None
                    else item
                    for item in configuration.plugins
                ),
                "configuration_scopes": tuple(
                    scope.model_copy(
                        update={
                            "configurations": tuple(
                                followed(item) for item in scope.configurations
                            )
                        }
                    )
                    for scope in configuration.configuration_scopes
                ),
                "instance_configurations": tuple(
                    followed(item) for item in configuration.instance_configurations
                ),
            }
        )
    )


def resolved_secrets(lineage: ContextLineage) -> tuple[ResolvedSecret, ...]:
    """What each secret name means to the leaf: the nearest statement decides."""

    secrets: dict[SecretName, ResolvedSecret] = {}
    for node, revision in zip(lineage.nodes, lineage.revisions, strict=True):
        for binding in node.declarations.secret_bindings:
            secrets[binding.name] = ResolvedSecret(
                name=binding.name, binding=binding, origin=revision
            )
        for name in node.declarations.disabled_secrets:
            secrets[name] = ResolvedSecret(name=name, binding=None, origin=revision)
    return tuple(secrets[name] for name in sorted(secrets))


def resolve_context(
    lineage: ContextLineage,
    *,
    defaults: ExecutionSettings | ResolvedSettings = _EMPTY_SETTINGS,
    run_sandbox: SandboxMode | None = None,
    run_approval: ApprovalPolicy | None = None,
) -> ResolvedContext:
    """Resolve one admitted root-to-leaf snapshot without copying declarations."""

    default_values = (
        defaults.values if isinstance(defaults, ResolvedSettings) else defaults
    )
    values = default_values.model_dump(mode="python")
    scopes: dict[str, OwnerScopeKind | None] = dict.fromkeys(values)
    origins: dict[str, ContextRevision | None] = dict.fromkeys(values)
    if isinstance(defaults, ResolvedSettings):
        scopes.update({name: defaults.origin.get(name) for name in values})
    plugins: dict[PluginName, ResolvedPlugin] = {}
    permission_scopes: list[ResolvedPermissionDeclarations] = []
    for node, revision in zip(lineage.nodes, lineage.revisions, strict=True):
        declarations = node.declarations
        permission_scopes.append(
            ResolvedPermissionDeclarations(
                origin=revision,
                permissions=declarations.permissions,
            )
        )
        stated = declarations.settings.model_dump(mode="python", exclude_none=True)
        # Sandbox, approval and network are one global pair plus a run flag.
        for host_field in ("sandbox", "approval", "network"):
            stated.pop(host_field, None)
        values.update(stated)
        scopes.update(dict.fromkeys(stated, OwnerScopeKind.CONTEXT))
        origins.update(dict.fromkeys(stated, revision))
        for binding in declarations.plugin_bindings:
            plugins[binding.name] = ResolvedPlugin(
                name=binding.name, binding=binding, origin=revision
            )
        for name in declarations.disabled_plugins:
            # A core plugin is never disabled; a disable stored before it was
            # core has no effect.
            if name not in CORE_PLUGINS:
                plugins[name] = ResolvedPlugin(name=name, binding=None, origin=revision)
    if isinstance(defaults, ResolvedSettings):
        # Such a disable removed its Context's own binding, which may have been
        # the only one in the lineage.
        disabled = {
            name
            for node in lineage.nodes
            for name in node.declarations.disabled_plugins
        }
        for binding in defaults.core_bindings:
            if binding.name in disabled and binding.name not in plugins:
                plugins[binding.name] = ResolvedPlugin(
                    name=binding.name, binding=binding, origin=lineage.revisions[0]
                )

    for name, override in (("sandbox", run_sandbox), ("approval", run_approval)):
        if override is not None:
            values[name] = override
            scopes[name] = OwnerScopeKind.CONTEXT
            origins[name] = lineage.revisions[-1]
    return ResolvedContext(
        layer=lineage.nodes[-1].layer,
        workspace_id=workspace_of(
            (node.context_id, node.layer) for node in lineage.nodes
        ),
        instance_configurations=(
            defaults.plugin_configurations
            if isinstance(defaults, ResolvedSettings)
            else ()
        ),
        lineage=lineage.revisions,
        permission_scopes=tuple(permission_scopes),
        configuration_scopes=tuple(
            ContextConfigurationScope(
                origin=revision,
                configurations=node.declarations.plugin_configurations,
            )
            for node, revision in zip(lineage.nodes, lineage.revisions, strict=True)
        ),
        settings=ExecutionSettings.model_validate(values),
        setting_origins=tuple(
            SettingOrigin(name=name, scope=scopes[name], origin=origin)
            for name, origin in origins.items()
        ),
        plugins=tuple(plugins[name] for name in sorted(plugins)),
        secrets=resolved_secrets(lineage),
    )


def addressed_body(configuration: ResolvedContext) -> JsonObject:
    """The body a configuration is stored and named by.

    A setting added after earlier releases wrote their stores is left out
    while it is unset and has no origin, so a configuration recorded before
    the setting existed keeps the address its record holds.
    """

    body = configuration.model_dump(mode="json")
    settings = body.get("settings")
    origins = body.get("setting_origins")
    if not isinstance(settings, dict) or not isinstance(origins, list):
        return body
    unset = {
        item["name"]
        for item in origins
        if isinstance(item, dict)
        and item.get("name") in _UNSET_LATER_SETTINGS
        and item.get("scope") is None
        and settings.get(item["name"]) is None
    }
    if not unset:
        return body
    return {
        **body,
        "settings": {
            name: value for name, value in settings.items() if name not in unset
        },
        "setting_origins": [
            item
            for item in origins
            if not (isinstance(item, dict) and item.get("name") in unset)
        ],
    }
