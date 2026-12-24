"""Closed contracts for durable asynchronous Handle completion."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import OperationOutcome, SyscallError, SyscallResult
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field


@unique
class HandleIdentityKind(StrEnum):
    CODE = "code"
    SHELL_INVOCATION = "shell_invocation"
    MCP_CALL = "mcp_call"
    WEB_DOWNLOAD = "web_download"
    RUNTIME_INSTALL = "runtime_install"
    RUNTIME_PACKAGE = "runtime_package"
    WEB_SEARCH = "web_search"
    WEB_REQUEST = "web_request"
    EMAIL_CONNECT = "email_connect"
    IM_SETUP = "im_setup"
    IM_ACTIVATION = "im_activation"
    # Readiness recorded for a creator's goal result before Contexts lost
    # their goal; no Handle produces it now, and recorded facts still decode.
    CONTEXT_GOAL = "context_goal"
    BROWSER_WAIT = "browser_wait"


@unique
class BrowserWaitKind(StrEnum):
    """The serializable Playwright wait family named by a BrowserWaitHandle."""

    PAGE_EVENT = "page_event"
    LOCATOR_STATE = "locator_state"
    PAGE_URL = "page_url"
    PAGE_LOAD = "page_load"
    PAGE_FUNCTION = "page_function"
    LOCATOR_FUNCTION = "locator_function"


@unique
class HandleCompletionKind(StrEnum):
    """Which payload one driver-reported completion carries.

    This is the shape of the completion, not the outcome it reports: a driver
    that produced a value while the requested work failed reports
    ``CARRIES_RESULT`` with an ``OperationOutcome.FAILED`` status.
    """

    CARRIES_RESULT = "carries_result"
    CARRIES_ERROR = "carries_error"


@unique
class ShellInvocationExecutionKind(StrEnum):
    PERSISTENT_SESSION = "persistent_session"
    SUDO = "sudo"
    EXTERNAL = "external"


@unique
class ShellInvocationExecutionBoundary(StrEnum):
    TASK_SANDBOX = "task_sandbox"
    HOST = "host"


class ShellInvocationIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.SHELL_INVOCATION] = (
        HandleIdentityKind.SHELL_INVOCATION
    )
    invocation_id: str = Field(min_length=1)
    session_id: str = ""
    command: tuple[str, ...] = Field(min_length=1)
    execution_kind: ShellInvocationExecutionKind = (
        ShellInvocationExecutionKind.PERSISTENT_SESSION
    )
    execution_boundary: ShellInvocationExecutionBoundary = (
        ShellInvocationExecutionBoundary.TASK_SANDBOX
    )


class McpCallIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.MCP_CALL] = HandleIdentityKind.MCP_CALL
    call_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    server_name: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)


class WebDownloadIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.WEB_DOWNLOAD] = HandleIdentityKind.WEB_DOWNLOAD
    download_id: str = Field(min_length=1)
    url: str = Field(min_length=1)


class WebSearchIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.WEB_SEARCH] = HandleIdentityKind.WEB_SEARCH
    search_id: str = Field(min_length=1)
    query: str = Field(min_length=1)


class WebRequestIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.WEB_REQUEST] = HandleIdentityKind.WEB_REQUEST
    request_id: str = Field(min_length=1)
    method: str = Field(min_length=1)
    url: str = Field(min_length=1)


class RuntimePackageIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.RUNTIME_PACKAGE] = (
        HandleIdentityKind.RUNTIME_PACKAGE
    )
    package_id: str = Field(min_length=1)
    action: str = Field(min_length=1)
    spec: str | None = None


class RuntimeInstallIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.RUNTIME_INSTALL] = (
        HandleIdentityKind.RUNTIME_INSTALL
    )
    install_id: str = Field(min_length=1)
    requirements: tuple[str, ...] = Field(min_length=1)


class EmailConnectIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.EMAIL_CONNECT] = HandleIdentityKind.EMAIL_CONNECT
    connect_id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class IMSetupIdentity(BaseModel):
    """Which provider onboarding session one setup round belongs to.

    Only the session's address: no setup field value, credential or QR content
    is part of a Handle identity or of the request arguments recorded with it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.IM_SETUP] = HandleIdentityKind.IM_SETUP
    session_id: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)


class IMActivationDelivery(BaseModel):
    """The immutable attachment and canonical greeting an activation observes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    session_id: str = ""
    message_id: MessageId
    setup_person_conversation: bool = False
    setup_person: str = ""


class IMActivationIdentity(BaseModel):
    """Which configured IM profile one activation waits to attach."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.IM_ACTIVATION] = HandleIdentityKind.IM_ACTIVATION
    activation_id: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    delivery: IMActivationDelivery | None = None


class CodeHandleIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.CODE] = HandleIdentityKind.CODE
    code_id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ContextGoalIdentity(BaseModel):
    """A creator's goal-result readiness recorded before Contexts lost their goal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.CONTEXT_GOAL] = HandleIdentityKind.CONTEXT_GOAL
    context_id: ContextId


class BrowserWaitIdentity(BaseModel):
    """The Host-owned browser wait that one durable Handle names."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleIdentityKind.BROWSER_WAIT] = HandleIdentityKind.BROWSER_WAIT
    wait_id: str = Field(min_length=1)
    browser_id: str = Field(min_length=1)
    page_id: str = Field(min_length=1)
    wait_kind: Literal[
        BrowserWaitKind.PAGE_EVENT,
        BrowserWaitKind.LOCATOR_STATE,
        BrowserWaitKind.PAGE_URL,
        BrowserWaitKind.PAGE_LOAD,
        BrowserWaitKind.PAGE_FUNCTION,
        BrowserWaitKind.LOCATOR_FUNCTION,
    ]
    event: str = ""
    state: str = ""


HandlePublicIdentity = Annotated[
    CodeHandleIdentity
    | ShellInvocationIdentity
    | McpCallIdentity
    | WebDownloadIdentity
    | RuntimeInstallIdentity
    | RuntimePackageIdentity
    | WebSearchIdentity
    | WebRequestIdentity
    | EmailConnectIdentity
    | IMSetupIdentity
    | IMActivationIdentity
    | ContextGoalIdentity
    | BrowserWaitIdentity,
    Field(discriminator="kind"),
]


class HandleOperationSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    identity: HandlePublicIdentity
    operation: str = Field(min_length=1)
    # None is an explicit durable-operation choice: the owner must cancel or
    # complete the operation; the runtime does not synthesize a deadline.
    timeout_seconds: float | None = Field(gt=0.0)
    host_admission: WebTransferAdmission | None = None
    # True leaves the Operation pre-effect after submission. A driver that
    # queues the work behind its own worker records the start itself, through
    # `record_handle_operation_started`, when the worker begins sending.
    defer_start: bool = False


class HandleCompletionWithResult(BaseModel):
    """A driver produced a value, so the work succeeded.

    An Operation has one outcome. Work that failed completes with
    ``HandleCompletionWithError`` even when it produced output, so a value is
    never paired with a failed status.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleCompletionKind.CARRIES_RESULT] = (
        HandleCompletionKind.CARRIES_RESULT
    )
    operation_id: OperationId
    identity: HandlePublicIdentity
    operation: str = Field(min_length=1)
    status: Literal[OperationOutcome.SUCCEEDED] = OperationOutcome.SUCCEEDED
    result: SyscallResult
    # The external sources the work read, each with the version it read.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class HandleCompletionWithError(BaseModel):
    """A driver produced no value; ``status`` names which failure ended it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[HandleCompletionKind.CARRIES_ERROR] = (
        HandleCompletionKind.CARRIES_ERROR
    )
    operation_id: OperationId
    identity: HandlePublicIdentity
    operation: str = Field(min_length=1)
    status: OperationOutcome
    error: SyscallError


HandleCompletion = Annotated[
    HandleCompletionWithResult | HandleCompletionWithError,
    Field(discriminator="kind"),
]


class HandleReady(BaseModel):
    """Durable owner-targeted readiness fact; result data stays in OperationState."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    owner_run_id: RunId
    identity: HandlePublicIdentity
    operation: str = Field(min_length=1)
    status: OperationOutcome
    error_summary: str | None = None


__all__ = [
    "BrowserWaitIdentity",
    "BrowserWaitKind",
    "CodeHandleIdentity",
    "ContextGoalIdentity",
    "EmailConnectIdentity",
    "HandleCompletion",
    "HandleCompletionKind",
    "HandleCompletionWithError",
    "HandleCompletionWithResult",
    "HandleIdentityKind",
    "HandleOperationSubmission",
    "HandlePublicIdentity",
    "HandleReady",
    "IMActivationIdentity",
    "IMSetupIdentity",
    "McpCallIdentity",
    "RuntimeInstallIdentity",
    "RuntimePackageIdentity",
    "ShellInvocationExecutionBoundary",
    "ShellInvocationExecutionKind",
    "ShellInvocationIdentity",
    "WebDownloadIdentity",
    "WebRequestIdentity",
    "WebSearchIdentity",
]
