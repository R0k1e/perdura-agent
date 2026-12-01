"""Personal changes the instance as the person does, each change behind their card.

Every operation here is Personal's only. Preparation freezes the exact change
and refuses one that could never apply before any card is asked; the card
names that change as a person-answered object, so only the person's answer on
it authorizes the change. Execution then submits the same Instance commands
the person's settings and Plugin surfaces submit.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    InstancePluginConfigureRequest,
    InstancePluginRequest,
    InstancePluginVersionRequest,
    InstanceSecretRequest,
    InstanceSettingRequest,
)
from perdura.abi.execution.settings_fields import SETTINGS_FIELDS
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    INSTANCE_CREDENTIAL_DELETION_RESOURCE,
    INSTANCE_PLUGIN_CHANGE_RESOURCE,
    INSTANCE_SETTING_CHANGE_RESOURCE,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.scoped_settings import (
    INSTANCE_SETTINGS_PLANE_FIELDS,
    instance_settings_scoped_patch_from_fields,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)

PERSONAL_INSTANCE_SETTINGS: tuple[str, ...] = tuple(
    field.name
    for field in SETTINGS_FIELDS
    if OwnerScopeKind.INSTANCE in field.settings_plane_scopes
    and field.name in INSTANCE_SETTINGS_PLANE_FIELDS
    and not field.person_only
)
"""The Instance settings Personal may write; the person writes every other one."""

_RESTART_REQUIRED = frozenset(
    field.name for field in SETTINGS_FIELDS if field.restart_required
)


class InstanceAdministrationRuntime(
    InstanceSettingsRuntime, PluginCatalogRuntime, Protocol
):
    """The Instance writer the person's settings and Plugin surfaces use."""


class InstanceChange(BaseModel):
    """One exact instance change, frozen before the person answers its card."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: ContextHostOperation
    kind: str
    identity: str
    reason: str
    arguments: JsonObject


def _shown(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


class PersonalInstanceAdministration:
    def __init__(
        self,
        *,
        runtime: InstanceAdministrationRuntime,
        settings: SettingsUseCases,
        plugins: PluginUseCases,
        directory: Callable[[], ContextDirectory],
        backend_changed: Callable[[], None],
    ) -> None:
        """``backend_changed`` is the invalidation the person's settings writes
        call, so every open backend view reads the change again."""

        self._backend_changed = backend_changed
        self._runtime = runtime
        self._settings = settings
        self._plugins = plugins
        self._directory = directory

    def _require_personal(self, caller: ContextCaller) -> None:
        entry = self._directory().entry(caller.context_id)
        if entry is None or entry.intent.layer is not AgentRole.PERSONAL:
            raise ContextAccessDenied(
                "Only the Personal Agent changes the instance; a workspace keeps its own scope"
            )

    def prepare(
        self,
        caller: ContextCaller,
        operation: ContextHostOperation,
        request: BaseModel,
    ) -> InstanceChange:
        """The exact change and its card text, or a refusal before any card."""

        self._require_personal(caller)
        state = self._runtime.state
        arguments = _JSON_OBJECT.validate_python(request.model_dump(mode="json"))
        match request:
            case InstanceSecretRequest(name=name):
                if all(
                    binding.name != name for binding in state.settings.secret_bindings
                ):
                    raise ValueError(
                        f"The instance stores no secret named {name!r}; stored: "
                        + ", ".join(
                            sorted(str(b.name) for b in state.settings.secret_bindings)
                        )
                    )
                return InstanceChange(
                    operation=operation,
                    kind=INSTANCE_CREDENTIAL_DELETION_RESOURCE,
                    identity=str(name),
                    reason=f"Delete the instance secret {name!r}; anything that reads it stops working",
                    arguments=arguments,
                )
            case InstancePluginConfigureRequest(
                name=name, version=version, values=values
            ):
                self._plugins.require_catalog_package(self._runtime, name, version)
                digest = hashlib.sha256(_shown(values).encode()).hexdigest()[:16]
                fields = ", ".join(sorted(values)) or "no fields"
                return InstanceChange(
                    operation=operation,
                    kind=INSTANCE_PLUGIN_CHANGE_RESOURCE,
                    identity=f"configure {name}@{version} {fields} #{digest}",
                    reason=f"Configure the Plugin {name} {version} for the whole instance: set {fields}",
                    arguments=arguments,
                )
            case InstancePluginVersionRequest(name=name, version=version):
                self._plugins.require_catalog_package(self._runtime, name, version)
                return InstanceChange(
                    operation=operation,
                    kind=INSTANCE_PLUGIN_CHANGE_RESOURCE,
                    identity=f"enable {name}@{version}",
                    reason=f"Enable the Plugin {name} {version} for every workspace of this instance",
                    arguments=arguments,
                )
            case InstancePluginRequest(name=name):
                if state.plugins.binding(name) is None:
                    raise ValueError(
                        f"The Plugin {name!r} is not enabled at instance scope"
                    )
                return InstanceChange(
                    operation=operation,
                    kind=INSTANCE_PLUGIN_CHANGE_RESOURCE,
                    identity=f"disable {name}",
                    reason=f"Disable the Plugin {name} for the whole instance",
                    arguments=arguments,
                )
            case InstanceSettingRequest(name=name, value=value):
                if name not in PERSONAL_INSTANCE_SETTINGS:
                    raise ValueError(
                        f"Personal cannot write the instance setting {name!r}; it "
                        "writes: " + ", ".join(PERSONAL_INSTANCE_SETTINGS)
                    )
                # Refuses a value the instance would refuse, before any card.
                instance_settings_scoped_patch_from_fields({name: value})
                current = getattr(state.settings, name, None)
                restart = (
                    "; it takes effect when the Host next starts"
                    if name in _RESTART_REQUIRED
                    else ""
                )
                shown_current = _shown(
                    current.model_dump(mode="json")
                    if isinstance(current, BaseModel)
                    else current
                )
                return InstanceChange(
                    operation=operation,
                    kind=INSTANCE_SETTING_CHANGE_RESOURCE,
                    identity=f"{name}={_shown(value)}",
                    reason=f"Set the instance setting {name} to {_shown(value)} (now {shown_current}){restart}",
                    arguments=arguments,
                )
            case _:
                raise TypeError("Instance administration received another request")

    async def execute(
        self, caller: ContextCaller, change: InstanceChange
    ) -> JsonObject:
        """Make the change the person approved on its card."""

        self._require_personal(caller)
        key = IdempotencyKey(f"personal-instance:{caller.operation_id}")
        arguments = change.arguments
        match change.operation:
            case ContextHostOperation.INSTANCE_DELETE_SECRET:
                await self._settings.remove_instance_secret(
                    self._runtime, str(arguments["name"]), key
                )
                self._backend_changed()
                return {"name": arguments["name"], "deleted": True}
            case ContextHostOperation.INSTANCE_ENABLE_PLUGIN:
                await self._plugins.activate_instance(
                    self._runtime,
                    name=PluginName(str(arguments["name"])),
                    version=PluginVersion(str(arguments["version"])),
                    idempotency_key=key,
                )
                return {
                    "name": arguments["name"],
                    "version": arguments["version"],
                    "enabled": True,
                }
            case ContextHostOperation.INSTANCE_DISABLE_PLUGIN:
                await self._plugins.deactivate_instance(
                    self._runtime,
                    name=PluginName(str(arguments["name"])),
                    idempotency_key=key,
                )
                return {"name": arguments["name"], "enabled": False}
            case ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN:
                values = arguments["values"]
                if not isinstance(values, dict):
                    raise TypeError("Plugin configuration values are a mapping")
                view = await self._plugins.write_instance_config(
                    self._runtime,
                    str(arguments["name"]),
                    str(arguments["version"]),
                    dict(values),
                    key,
                )
                return {
                    "name": arguments["name"],
                    "version": arguments["version"],
                    "configured": list(sorted(view.local_values)),
                }
            case ContextHostOperation.INSTANCE_WRITE_SETTING:
                name = str(arguments["name"])
                await self._settings.patch_instance(
                    self._runtime,
                    instance_settings_scoped_patch_from_fields(
                        {name: arguments["value"]}
                    ),
                    key,
                )
                self._backend_changed()
                current = getattr(self._runtime.state.settings, name, None)
                return {
                    "name": name,
                    "value": current.model_dump(mode="json")
                    if isinstance(current, BaseModel)
                    else current,
                }
            case _:
                raise TypeError("Not an instance administration operation")


INSTANCE_OPERATIONS = frozenset(
    {
        ContextHostOperation.INSTANCE_DELETE_SECRET,
        ContextHostOperation.INSTANCE_ENABLE_PLUGIN,
        ContextHostOperation.INSTANCE_DISABLE_PLUGIN,
        ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN,
        ContextHostOperation.INSTANCE_WRITE_SETTING,
    }
)


__all__ = [
    "INSTANCE_OPERATIONS",
    "PERSONAL_INSTANCE_SETTINGS",
    "InstanceAdministrationRuntime",
    "InstanceChange",
    "PersonalInstanceAdministration",
]
