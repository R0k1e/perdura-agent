"""Native Context calls from an admitted Run's Step to the Host."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import TYPE_CHECKING, Protocol, Self, runtime_checkable

from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.execution.python_value import PythonValueRef, PythonValueTransfer
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.runtime_settings import McpUrlUserinfo
from perdura.abi.plugin.security import OpaqueSecretRef, SecretArg
from perdura.abi.tool.search_plane import SearchPlane
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginName,
    PluginVersion,
    RunId,
    SecretName,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from perdura.abi.execution.context import StepKernelCtx


@unique
class ContextHostOperation(StrEnum):
    CREATE = "agents.create"
    OPEN = "workspace.open"
    SEND = "agents.send"
    DELEGATE = "agents.delegate"
    LIST = "workspace.list"
    SEARCH = "agents.search"
    SETTINGS_SCHEMA = "workspace.settings.schema"
    SETTINGS = "workspace.settings.read"
    CONFIGURE = "workspace.settings.configure"
    ENABLE_PLUGIN = "workspace.plugins.enable"
    CONFIGURE_PLUGIN = "workspace.plugins.configure"
    DISABLE_PLUGIN = "workspace.plugins.disable"
    CAPABILITIES = "agents.capabilities"
    SECRETS = ".".join(("workspace", "secrets", "list"))
    STORE_SECRET = ".".join(("workspace", "secrets", "store"))
    CLOSE = "agents.close"
    REOPEN = "agents.reopen"
    CANCEL = "agents.cancel"
    PAUSE = "agents.pause"
    RESUME = "agents.resume"
    HISTORY = "agents.history"
    DELIVERIES = "agents.deliveries"
    FETCH = "agents.fetch"
    REGISTER_MCP_SERVER = "mcp.register"
    # Personal's operations on a workspace it reaches through its AgentHandle.
    RENAME = "agents.rename"
    REVISE = "agents.revise"
    DELETE = "agents.delete"
    DELETE_SECRET = ".".join(("workspace", "secrets", "delete"))
    # Personal's operations on the instance, each behind the person's card.
    INSTANCE_DELETE_SECRET = ".".join(("instance", "secrets", "delete"))
    INSTANCE_ENABLE_PLUGIN = "instance.plugins.enable"
    INSTANCE_DISABLE_PLUGIN = "instance.plugins.disable"
    INSTANCE_CONFIGURE_PLUGIN = "instance.plugins.configure"
    INSTANCE_WRITE_SETTING = "instance.settings.write"


CONTEXT_CREATION_OPERATIONS = frozenset(
    {ContextHostOperation.CREATE, ContextHostOperation.OPEN}
)
# Writes the caller's own Context configuration for a Tool another module owns;
# that module registers the operation and calls the Host through this port.
DELEGATED_CONTEXT_OPERATIONS = frozenset({ContextHostOperation.REGISTER_MCP_SERVER})


class ContextCaller(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    operation_id: OperationId


class ContextRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ContextCreateOptions(ContextRequest):
    """One declaration of the invocation options shared by both boundaries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str = Field(min_length=1)
    arguments_excerpt: str | None = None
    # The return contract as the child's Agent reads it; see
    # return_contract_excerpt. Absent exactly when no contract is declared.
    return_contract_excerpt: str | None = None
    files: tuple[str, ...] = ()
    # workspace.open only: an existing Host folder to be the workspace
    # directory, and a configured model id for the workspace.
    folder: str | None = Field(default=None, min_length=1)
    model_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def valid_invocation(self) -> Self:
        if not self.goal.strip():
            raise ValueError("Context goal requires non-whitespace text")
        return self


class ContextCreateRequest(ContextCreateOptions):
    """Sandbox transfers consumed before a canonical syscall is recorded."""

    arguments_transfer: PythonValueTransfer | None = None
    return_contract_transfer: PythonValueTransfer | None = None


class ContextCreateAdmission(ContextCreateOptions):
    """Durable references accepted by the Host after transfer admission."""

    arguments_ref: PythonValueRef
    return_contract_ref: PythonValueRef | None


class ContextCreateReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId


class ContextTargetRequest(ContextRequest):
    context_id: ContextId


class ContextListRequest(ContextRequest):
    include_archived: bool = False


class ContextSearchRequest(ContextRequest):
    context_id: ContextId | None
    query: str
    plane: SearchPlane
    limit: int | None


class ContextConfigureRequest(ContextTargetRequest):
    patch: ExecutionContextSettingsPatch
    reason: str = ""


class ContextPluginRequest(ContextTargetRequest):
    name: PluginName


class ContextEnableRequest(ContextPluginRequest):
    version: PluginVersion


class ContextPluginConfigureRequest(ContextPluginRequest):
    params: JsonObject
    secret_args: dict[str, SecretArg]
    removals: tuple[PluginConfigEntryRemoval, ...]


class ContextRegisterMcpServerRequest(ContextRequest):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    name: str
    url: str = Field(repr=False)
    query_credentials: dict[str, OpaqueSecretRef] | None = None
    userinfo: McpUrlUserinfo | None = None


class ContextStoreSecretRequest(ContextTargetRequest):
    name: SecretName
    secret_value: str = Field(repr=False)


class ContextHistoryRequest(ContextTargetRequest):
    limit: int = Field(default=20, ge=1)
    step_seq: int | None = Field(default=None, ge=0)
    before: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    work_item_id: WorkItemId | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )


class ContextFetchRequest(ContextTargetRequest):
    delivery: str = Field(min_length=1)
    to: str | None = Field(default=None, min_length=1)


class ContextDeliveryView(BaseModel):
    """One file a Context delivered, as its parent lists it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    kind: str
    name: str
    media_type: str
    size: int
    delivered_at: float


class DeliveredFile(BaseModel):
    """One delivered file a parent may copy; bytes only when the copy executes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    media_type: str
    size: int = Field(ge=0)
    content: bytes | None = Field(default=None, repr=False)


class ContextSendRequest(ContextTargetRequest):
    message: str = Field(min_length=1)
    files: tuple[str, ...] = ()


class DelegationParent(BaseModel):
    """The delegating Agent's own WorkItem a delegation is made for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId


class ContextDelegateRequest(ContextTargetRequest):
    """Delegate one task to an Agent below the caller: a message plus its WorkItem.

    ``returns`` is a JSON Schema the owner's result is checked against;
    ``inputs`` is a JSON object handed to the owner with the task.
    """

    task: str = Field(min_length=1, max_length=4000)
    done_when: tuple[str, ...] | None = None
    returns: JsonObject | None = None
    inputs: JsonObject | None = None
    parent: DelegationParent | None = None
    files: tuple[str, ...] = ()


class ContextRenameRequest(ContextTargetRequest):
    title: str = Field(min_length=1)

    @model_validator(mode="after")
    def _named(self) -> Self:
        if not self.title.strip():
            raise ValueError("A workspace title must not be blank")
        return self


class ContextReviseRequest(ContextTargetRequest):
    goal: str = Field(min_length=1)

    @model_validator(mode="after")
    def _stated(self) -> Self:
        if not self.goal.strip():
            raise ValueError("A workspace goal must not be blank")
        return self


class ContextSecretRequest(ContextTargetRequest):
    name: SecretName


class InstanceSecretRequest(ContextRequest):
    name: SecretName


class InstancePluginRequest(ContextRequest):
    name: PluginName


class InstancePluginVersionRequest(InstancePluginRequest):
    version: PluginVersion


class InstancePluginConfigureRequest(InstancePluginVersionRequest):
    values: JsonObject


class InstanceSettingRequest(ContextRequest):
    name: str = Field(min_length=1)
    value: JsonValue


_CONTEXT_REQUEST_TYPES: dict[ContextHostOperation, type[ContextRequest]] = {
    ContextHostOperation.CREATE: ContextCreateAdmission,
    ContextHostOperation.OPEN: ContextCreateAdmission,
    ContextHostOperation.SEND: ContextSendRequest,
    ContextHostOperation.DELEGATE: ContextDelegateRequest,
    ContextHostOperation.LIST: ContextListRequest,
    ContextHostOperation.SEARCH: ContextSearchRequest,
    ContextHostOperation.SETTINGS_SCHEMA: ContextTargetRequest,
    ContextHostOperation.SETTINGS: ContextTargetRequest,
    ContextHostOperation.CONFIGURE: ContextConfigureRequest,
    ContextHostOperation.ENABLE_PLUGIN: ContextEnableRequest,
    ContextHostOperation.CONFIGURE_PLUGIN: ContextPluginConfigureRequest,
    ContextHostOperation.DISABLE_PLUGIN: ContextPluginRequest,
    ContextHostOperation.CAPABILITIES: ContextTargetRequest,
    ContextHostOperation.SECRETS: ContextTargetRequest,
    ContextHostOperation.STORE_SECRET: ContextStoreSecretRequest,
    ContextHostOperation.CLOSE: ContextTargetRequest,
    ContextHostOperation.REOPEN: ContextTargetRequest,
    ContextHostOperation.CANCEL: ContextTargetRequest,
    ContextHostOperation.PAUSE: ContextTargetRequest,
    ContextHostOperation.RESUME: ContextTargetRequest,
    ContextHostOperation.HISTORY: ContextHistoryRequest,
    ContextHostOperation.DELIVERIES: ContextTargetRequest,
    ContextHostOperation.FETCH: ContextFetchRequest,
    ContextHostOperation.REGISTER_MCP_SERVER: ContextRegisterMcpServerRequest,
    ContextHostOperation.RENAME: ContextRenameRequest,
    ContextHostOperation.REVISE: ContextReviseRequest,
    ContextHostOperation.DELETE: ContextTargetRequest,
    ContextHostOperation.DELETE_SECRET: ContextSecretRequest,
    ContextHostOperation.INSTANCE_DELETE_SECRET: InstanceSecretRequest,
    ContextHostOperation.INSTANCE_ENABLE_PLUGIN: InstancePluginVersionRequest,
    ContextHostOperation.INSTANCE_DISABLE_PLUGIN: InstancePluginRequest,
    ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN: InstancePluginConfigureRequest,
    ContextHostOperation.INSTANCE_WRITE_SETTING: InstanceSettingRequest,
}


def parse_context_request(
    operation: ContextHostOperation, arguments: JsonObject
) -> ContextRequest:
    return _CONTEXT_REQUEST_TYPES[operation].model_validate(arguments)


def validate_context_request(
    operation: ContextHostOperation, request: ContextRequest
) -> None:
    if type(request) is not _CONTEXT_REQUEST_TYPES[operation]:
        raise ValueError("Context operation requires its exact typed request")


def require_context_request[Request: ContextRequest](
    request: ContextRequest, expected: type[Request]
) -> Request:
    if not isinstance(request, expected):
        raise ValueError("Context operation received a different typed request")
    return request


class ContextOperationPort(Protocol):
    async def prepare(
        self,
        operation: ContextHostOperation,
        request: ContextRequest,
        *,
        caller: ContextCaller,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        """Prepare exact typed input and Host-derived authorization targets."""
        ...

    async def delivered_file(
        self,
        caller: ContextCaller,
        request: ContextFetchRequest,
        *,
        preparation: bool,
    ) -> DeliveredFile:
        """One file a direct child delivered; its bytes only outside preparation."""
        ...


@runtime_checkable
class ContextOperationContext(Protocol):
    @property
    def context_id(self) -> ContextId: ...

    @property
    def run_id(self) -> RunId: ...

    @property
    def operation_id(self) -> OperationId: ...

    @property
    def context_operations(self) -> ContextOperationPort: ...


def require_context_operations(context: object) -> ContextOperationContext:
    if not isinstance(context, ContextOperationContext):
        raise RuntimeError(
            "Context operations require native Context and Run authority"
        )
    return context
