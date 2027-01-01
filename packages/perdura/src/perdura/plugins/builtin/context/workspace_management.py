"""Role-filtered management of the caller's space through canonical Context services."""

from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.security import OpaqueSecretRef, SecretArg
from perdura.abi.tool.availability import OWN_CONTEXT, OWN_SPACE
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)
_JSON_ROWS = TypeAdapter(list[JsonObject])


async def _workspace_call(
    ctx: ISandboxCtx, operation: ContextHostOperation, payload: JsonObject | None = None
) -> object:
    return await ctx.sys_call(
        operation.value, {**(payload or {}), "context_id": ctx.context_id}
    )


class _WorkspaceManagement(Tool):
    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx


@builtin_tool(module="workspace.settings")
class WorkspaceSettingsSchemaTool(_WorkspaceManagement):
    contract = tool_contract(
        name="schema",
        availability=OWN_CONTEXT,
        signature='await workspace.settings.schema() -> {"fields": list[dict[str, object]]}',
        description="Read configurable fields and their existing writer restrictions.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.SETTINGS_SCHEMA.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await _workspace_call(self._ctx, ContextHostOperation.SETTINGS_SCHEMA)
        )


@builtin_tool(module="workspace.settings")
class WorkspaceSettingsTool(_WorkspaceManagement):
    contract = tool_contract(
        name="read",
        availability=OWN_CONTEXT,
        signature="await workspace.settings.read() -> dict[str, object]",
        description="Read effective setting values by name.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.SETTINGS.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        readings = _JSON_OBJECT.validate_python(
            await _workspace_call(self._ctx, ContextHostOperation.SETTINGS)
        )
        return {
            name: _JSON_OBJECT.validate_python(reading)["value"]
            for name, reading in readings.items()
        }


@builtin_tool(module="workspace.settings")
class WorkspaceConfigureTool(_WorkspaceManagement):
    contract = tool_contract(
        name="configure",
        availability=OWN_SPACE,
        signature="await workspace.settings.configure(patch: ExecutionContextSettingsPatch, *, reason: str = '') -> dict[str, SettingReadingDict]",
        description="Call schema() for writable fields and read() for current values, then configure({field: value}). Set a field to None to release it and inherit again; security fields are not writable here.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.CONFIGURE.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(
        self, patch: ExecutionContextSettingsPatch, *, reason: str = ""
    ) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await _workspace_call(
                self._ctx,
                ContextHostOperation.CONFIGURE,
                {"patch": patch.model_dump(mode="json"), "reason": reason},
            )
        )


@builtin_tool(module="workspace.plugins")
class WorkspaceEnablePluginTool(_WorkspaceManagement):
    contract = tool_contract(
        name="enable",
        availability=OWN_SPACE,
        signature='await workspace.plugins.enable(name: str, version: str) -> {"context_id": str, "revision": int, "lineage": list[{"context_id": str, "revision": int}], "read_only": bool, "bindings": list[{"name": str, "binding": dict[str, object] | None, "local_binding": dict[str, object] | None, "origin": {"context_id": str, "revision": int}, "disabled": bool}], "app_link": str | None}',
        description="Bind an admitted exact Plugin artifact locally; the approval names that package in this space. app_link is the Dashboard link to its app's page, None when it has no app.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.ENABLE_PLUGIN.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, name: str, version: str) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await _workspace_call(
                self._ctx,
                ContextHostOperation.ENABLE_PLUGIN,
                {"name": name, "version": version},
            )
        )


@builtin_tool(module="workspace.plugins")
class WorkspaceConfigurePluginTool(_WorkspaceManagement):
    contract = tool_contract(
        name="configure",
        availability=OWN_SPACE,
        signature='await workspace.plugins.configure(name: str, *, params: dict[str, object] | None = None, secret_args: dict[str, str | OpaqueSecretRef] | None = None, removals: list[PluginConfigEntryRemoval] | None = None) -> {"context_id": str, "revision": int, "lineage": list[{"context_id": str, "revision": int}], "config": dict[str, object]}',
        description="Configure an enabled Plugin here: params sets fields; secret_args accepts plaintext for this call or an OpaqueSecretRef; removals=[{field_name, entry_key}] drops an inherited entry while an omitted field remains inherited.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.CONFIGURE_PLUGIN.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(
        self,
        name: str,
        *,
        params: JsonObject | None = None,
        secret_args: dict[str, SecretArg] | None = None,
        removals: list[PluginConfigEntryRemoval] | None = None,
    ) -> JsonObject:
        arguments: JsonObject = {
            "name": name,
            "params": params or {},
            "secret_args": {
                key: value.model_dump(mode="json")
                if isinstance(value, OpaqueSecretRef)
                else value
                for key, value in (secret_args or {}).items()
            },
            "removals": [removal.model_dump(mode="json") for removal in removals or ()],
        }
        return _JSON_OBJECT.validate_python(
            await _workspace_call(
                self._ctx,
                ContextHostOperation.CONFIGURE_PLUGIN,
                arguments,
            )
        )


@builtin_tool(module="workspace.plugins")
class WorkspaceDisablePluginTool(_WorkspaceManagement):
    contract = tool_contract(
        name="disable",
        availability=OWN_SPACE,
        signature='await workspace.plugins.disable(name: str) -> {"context_id": str, "revision": int, "lineage": list[{"context_id": str, "revision": int}], "read_only": bool, "bindings": list[{"name": str, "binding": dict[str, object] | None, "local_binding": dict[str, object] | None, "origin": {"context_id": str, "revision": int}, "disabled": bool}]}',
        description="Disable a Plugin family in this Context, including inherited bindings.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.DISABLE_PLUGIN.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, name: str) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await _workspace_call(
                self._ctx,
                ContextHostOperation.DISABLE_PLUGIN,
                {"name": name},
            )
        )


@builtin_tool(module="workspace.secrets")
class WorkspaceSecretsTool(_WorkspaceManagement):
    contract = tool_contract(
        name="list",
        availability=OWN_CONTEXT,
        signature="await workspace.secrets.list() -> list[ContextSecretBindingDict]",
        description="List effective names, opaque references and declaring Contexts. Plaintext values are never returned.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.SECRETS.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> list[JsonObject]:
        return _JSON_ROWS.validate_python(
            await _workspace_call(self._ctx, ContextHostOperation.SECRETS)
        )


@builtin_tool(module="workspace.secrets")
class WorkspaceStoreSecretTool(_WorkspaceManagement):
    contract = tool_contract(
        name="store",
        availability=OWN_SPACE,
        signature="await workspace.secrets.store(name: str, secret_value: str) -> OpaqueSecretRef",
        description="Store a secret value you already hold and receive only its OpaqueSecretRef. To ask the person for a secret, use request_secret instead.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.STORE_SECRET.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, name: str, secret_value: SecretArg) -> OpaqueSecretRef:
        if not isinstance(secret_value, str):
            raise ValueError("store_secret requires a plaintext value")
        return OpaqueSecretRef.model_validate(
            await _workspace_call(
                self._ctx,
                ContextHostOperation.STORE_SECRET,
                {"name": name, "secret_value": secret_value},
            )
        )


@builtin_tool(module="workspace.secrets")
class WorkspaceDeleteSecretTool(_WorkspaceManagement):
    contract = tool_contract(
        name="delete",
        availability=OWN_SPACE,
        signature='await workspace.secrets.delete(name: str) -> {"name": str, "deleted": bool}',
        description="Delete a secret this space stores itself; an inherited one stays with the space that stores it.",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.DELETE_SECRET.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, name: str) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await _workspace_call(
                self._ctx, ContextHostOperation.DELETE_SECRET, {"name": name}
            )
        )
