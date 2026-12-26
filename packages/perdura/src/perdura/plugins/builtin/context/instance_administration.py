"""Personal's instance operations, each asked on a card naming the exact change."""

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import PERSONAL_ONLY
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

INSTANCE_CARD_SENTENCE = (
    "The person approves this exact change on a card; a denied card changes nothing."
)


def _contract(name: str, operation: ContextHostOperation, signature: str, text: str):
    return tool_contract(
        name=name,
        availability=PERSONAL_ONLY,
        signature=signature,
        description=f"{text} {INSTANCE_CARD_SENTENCE}",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({operation.value}),
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )


class _InstanceChange(Tool):
    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def _change(
        self, operation: ContextHostOperation, payload: JsonObject
    ) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await self._ctx.sys_call(operation.value, payload)
        )


@builtin_tool(module="instance.secrets")
class InstanceDeleteSecretTool(_InstanceChange):
    contract = _contract(
        "delete",
        ContextHostOperation.INSTANCE_DELETE_SECRET,
        'await instance.secrets.delete(name: str) -> {"name": str, "deleted": bool}',
        "Delete a secret the instance stores, such as a provider key; everything that reads it stops working.",
    )

    async def __call__(self, name: str) -> JsonObject:
        return await self._change(
            ContextHostOperation.INSTANCE_DELETE_SECRET, {"name": name}
        )


@builtin_tool(module="instance.plugins")
class InstanceEnablePluginTool(_InstanceChange):
    contract = _contract(
        "enable",
        ContextHostOperation.INSTANCE_ENABLE_PLUGIN,
        'await instance.plugins.enable(name: str, version: str) -> {"name": str, "version": str, "enabled": bool}',
        "Enable a package of the shared Plugin catalog for every workspace of the instance. workspace.plugins.install and install_remote add a package to the catalog.",
    )

    async def __call__(self, name: str, version: str) -> JsonObject:
        return await self._change(
            ContextHostOperation.INSTANCE_ENABLE_PLUGIN,
            {"name": name, "version": version},
        )


@builtin_tool(module="instance.plugins")
class InstanceDisablePluginTool(_InstanceChange):
    contract = _contract(
        "disable",
        ContextHostOperation.INSTANCE_DISABLE_PLUGIN,
        'await instance.plugins.disable(name: str) -> {"name": str, "enabled": bool}',
        "Disable a Plugin enabled for the whole instance.",
    )

    async def __call__(self, name: str) -> JsonObject:
        return await self._change(
            ContextHostOperation.INSTANCE_DISABLE_PLUGIN, {"name": name}
        )


@builtin_tool(module="instance.plugins")
class InstanceConfigurePluginTool(_InstanceChange):
    contract = _contract(
        "configure",
        ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN,
        'await instance.plugins.configure(name: str, version: str, values: dict[str, object]) -> {"name": str, "version": str, "configured": list[str]}',
        "Write a Plugin's instance configuration: values replaces what the instance sets for it, field by field, as the person's Plugin settings do.",
    )

    async def __call__(
        self, name: str, version: str, values: dict[str, JsonValue]
    ) -> JsonObject:
        return await self._change(
            ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN,
            {"name": name, "version": version, "values": values},
        )


@builtin_tool(module="instance.settings")
class InstanceWriteSettingTool(_InstanceChange):
    contract = _contract(
        "write",
        ContextHostOperation.INSTANCE_WRITE_SETTING,
        'await instance.settings.write(name: str, value: object) -> {"name": str, "value": object}',
        "Write one instance setting, the default every workspace inherits. A setting that decides a permission or carries a credential is the person's to write; a refused name lists the writable ones.",
    )

    async def __call__(self, name: str, value: JsonValue) -> JsonObject:
        return await self._change(
            ContextHostOperation.INSTANCE_WRITE_SETTING, {"name": name, "value": value}
        )
