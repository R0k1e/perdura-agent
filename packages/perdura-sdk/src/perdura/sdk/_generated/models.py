"""Generated Public SDK models.

Do not edit by hand. Type-boundary rationale: Any is retained only for JSON-valued Public HTTP
fields, including RemoteProblem.detail, whose payload structure is supplied by
the remote runtime or user at the network boundary.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel


class InteractionIntent(StrEnum):
    APPROVAL = "approval"
    CONFIRMATION = "confirmation"
    COLLECT_INPUT = "collect_input"
    COLLECT_SECRET = "_".join(("collect", "secret"))
    CHOOSE_ONE = "choose_one"
    CHOOSE_MANY = "choose_many"


class ChannelMessageDataKind(StrEnum):
    TEXT = "text"
    MEDIA = "media"
    INTERACTION_REQUEST = "interaction_request"
    INTERACTION_RESPONSE = "interaction_response"


class PermissionObjectKind(StrEnum):
    ALL = "all"
    FILESYSTEM = "filesystem"
    CONTEXT = "context"
    CHANNEL = "channel"
    MESSAGING_ACCOUNT = "messaging_account"
    MESSAGING_COUNTERPART = "messaging_counterpart"
    NETWORK_ENDPOINT = "network_endpoint"
    BROWSER_WORKSPACE = "browser_workspace"
    MCP_SERVER = "mcp_server"
    PLUGIN_BINDING = "plugin_binding"
    PLUGIN_CATALOG = "plugin_catalog"
    PYTHON_ENVIRONMENT = "python_environment"
    EXECUTION_ENVIRONMENT = "execution_environment"
    SECRET_BINDING = "secret_binding"
    WEBHOOK_ENDPOINT = "webhook_endpoint"
    RUNTIME_RESOURCE = "runtime_resource"
    SERVICE = "service"


class PermissionActionKind(StrEnum):
    COMMAND = "command"
    WEB_REQUEST = "web_request"
    SUBSCRIPTION = "subscription"


class ConfigValueKind(StrEnum):
    TEXT = "text"
    OPAQUE_SECRET_REF = "opaque_secret_ref"


class DriverKind(StrEnum):
    LLM = "llm"


class EventActivityKind(StrEnum):
    FIRED = "fired"
    SOURCE_REJECTED = "source_rejected"


class EventActionKind(StrEnum):
    CODE = "code"
    MSG = "msg"
    SPAWN = "spawn"


class EventSourceKind(StrEnum):
    FILE = "file"
    TIMER = "timer"
    WEBHOOK = "webhook"
    WORK_ITEM = "work_item"


class TimerScheduleKind(StrEnum):
    AT = "at"
    CRON = "cron"
    EVERY = "every"


class OwnerScopeKind(StrEnum):
    CONTEXT = "context"
    INSTANCE = "instance"


class RemoteProblemRefusal(StrEnum):
    APPLICATION = "application"
    APPLICATION_TEXT = "application_text"
    PLANE_SATURATION = "plane_saturation"
    REQUEST_VALIDATION = "request_validation"


class AddressableCommunicationOrigin(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]


class AgentRole(StrEnum):
    PERSONAL = "personal"
    WORKSPACE = "workspace"
    CHILD = "child"


class AllPermissionObjects(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.ALL], Field(title="Kind")] = (
        PermissionObjectKind.ALL
    )


class ApplicationProblemDetail(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="allow",
        frozen=True,
    )


class ApplicationProblemTextDetail(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: str


class ApprovalDecision(StrEnum):
    """
    A person's answer to an approval.

    For a sandbox leaving, ``approve`` admits the shown item once, ``for_task``
    admits the chosen scope until the current goal settles, and ``always``
    stores the chosen scope on the instance. For a domain object, ``approve``
    and ``for_task`` both grant it for the current goal.
    """

    APPROVE = "approve"
    FOR_TASK = "for_task"
    ALWAYS = "always"
    DENY = "deny"


class ApprovalPolicy(StrEnum):
    """
    Whether leaving the sandbox asks the person or is refused.
    """

    ON_REQUEST = "on-request"
    NEVER = "never"


class Title(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Title")]


class ApprovalTermination(StrEnum):
    """
    How a non-grant answer ends the pending operation.

    All three terminate it. None of them asks again. A later change of a
    recorded block is a new operator command, not another automatic card.
    """

    DENY = "deny"
    KEEP_BLOCKED = "keep_blocked"
    CANCEL = "cancel"


class GoalEpoch(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Goal Epoch")]


class AuthorizationReviewStatus(StrEnum):
    OK = "ok"


class BackendDirectoryEntry(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    name: Annotated[str, Field(title="Name")]
    path: Annotated[Path, Field(title="Path")]


class BackendDirectoryLevel(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    current: Annotated[Path, Field(title="Current")]
    directories: Annotated[list[BackendDirectoryEntry], Field(title="Directories")]
    parent: Annotated[Path | None, Field(title="Parent")]


class BodyUploadApiV1ContextsContextIdUploadPost(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    file: Annotated[
        str,
        Field(
            json_schema_extra={"contentMediaType": "application/octet-stream"},
            title="File",
        ),
    ]


class BrowserWorkspacePermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.BROWSER_WORKSPACE], Field(title="Kind")
    ] = PermissionObjectKind.BROWSER_WORKSPACE
    profile_identity: Annotated[str, Field(min_length=1, title="Profile Identity")]


class OperationId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1)]


class CapturedFileChangeKind(StrEnum):
    """
    Which of two captured-write projection classes one recorded change is.

    Lives here so a Kernel projection can build the same shape without
    importing `perdura.app` -- an import the architecture DAG forbids
    (`[tool.importlinter.contracts]` "Exact DAG: kernel imports only approved
    owners" in `pyproject.toml`). `perdura.app.file_diffs` re-exports these
    three names.
    """

    DIFF = "diff"
    CHANGE_NO_DIFF = "change_no_diff"


class CelCondition(BaseModel):
    """
    One immutable, bounded CEL expression persisted by its owning contract.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expression: Annotated[str, Field(title="Expression")]


class FirstUnreadMessageId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="First Unread Message Id")]


class SourceContextId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1)]


class ChannelAttachmentView(BaseModel):
    """
    One attachment stated to a consumer that can resolve a ResourceId.

    The Dashboard exchanges the id for a download over an HTTP endpoint, so the
    id is spendable here. The Agent surface uses ``ProjectedAttachment``.
    """

    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    media_type: Annotated[str, Field(title="Media Type")]
    name: Annotated[str, Field(title="Name")]
    resource_id: Annotated[str, Field(min_length=1, title="Resource Id")]


class ChannelEventKind(StrEnum):
    KEEPALIVE = "keepalive"
    MESSAGE = "message"
    MESSAGE_UPDATED = "message_updated"


class ChannelLastMessageView(BaseModel):
    """
    What a Channel said most recently, stated where Channels are listed.

    Shares the shape of the reply-parent view and none of its meaning: that one
    answers "what does this Message answer", this one answers "what happened in
    here last". The part they genuinely share — how a Message is reduced to one
    bounded line — is shared as code, not as a name.
    """

    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]
    preview: Annotated[str, Field(max_length=512, min_length=1, title="Preview")]
    sender_display_name: Annotated[str, Field(title="Sender Display Name")]


class ChannelMediaMessageData(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    caption: Annotated[str, Field(title="Caption")]
    kind: Annotated[Literal[ChannelMessageDataKind.MEDIA], Field(title="Kind")] = (
        ChannelMessageDataKind.MEDIA
    )
    media_type: Annotated[str, Field(title="Media Type")]


class NextCursor(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Next Cursor")]


class ChannelMessageReplySummaryView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    reply_count: Annotated[int, Field(ge=1, title="Reply Count")]


class ContextId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Context Id")]


class ChannelParticipant(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    context_id: Annotated[ContextId | None, Field(title="Context Id")] = None
    endpoint_id: Annotated[str, Field(title="Endpoint Id")]
    endpoint_kind: Annotated[str, Field(title="Endpoint Kind")] = ""
    is_user: Annotated[bool, Field(title="Is User")] = False
    name: Annotated[str, Field(title="Name")]
    transport_label: Annotated[str | None, Field(title="Transport Label")] = None


class ChannelPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.CHANNEL], Field(title="Kind")] = (
        PermissionObjectKind.CHANNEL
    )


class LastSeenInfoMessageId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Last Seen Info Message Id")]


class ChannelSeen(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    last_seen_info_message_id: Annotated[
        LastSeenInfoMessageId | None, Field(title="Last Seen Info Message Id")
    ]


class ChannelSenderIdentity(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    avatar_label: Annotated[str, Field(title="Avatar Label")]
    context_id: Annotated[ContextId | None, Field(title="Context Id")] = None
    display_name: Annotated[str, Field(title="Display Name")]
    endpoint_id: Annotated[str, Field(title="Endpoint Id")]
    endpoint_kind: Annotated[str, Field(title="Endpoint Kind")]
    is_operator: Annotated[bool, Field(title="Is Operator")] = False
    is_user: Annotated[bool, Field(title="Is User")] = False
    transport_label: Annotated[str | None, Field(title="Transport Label")] = None


class ChannelTextMessageData(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    kind: Annotated[Literal[ChannelMessageDataKind.TEXT], Field(title="Kind")] = (
        ChannelMessageDataKind.TEXT
    )
    text: Annotated[str, Field(title="Text")]


class ChoiceOption(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    description: Annotated[str, Field(title="Description")] = ""
    label: Annotated[str, Field(min_length=1, title="Label")]
    preview: Annotated[str, Field(title="Preview")] = ""
    value: Annotated[str, Field(min_length=1, title="Value")]


class ChooseManyRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    body: Annotated[str, Field(title="Body")]
    intent: Annotated[Literal[InteractionIntent.CHOOSE_MANY], Field(title="Intent")]
    options: Annotated[list[ChoiceOption], Field(min_length=2, title="Options")]
    question: Annotated[str, Field(min_length=1, title="Question")]
    title: Annotated[str, Field(min_length=1, title="Title")]


class ChooseManyResponse(BaseModel):
    """
    Any unique options, free text, or both; never neither.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    custom_text: Annotated[str, Field(title="Custom Text")] = ""
    intent: Annotated[Literal[InteractionIntent.CHOOSE_MANY], Field(title="Intent")]
    selected_values: Annotated[list[str], Field(title="Selected Values")] = Field(
        default_factory=list
    )


class ChooseOneRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    body: Annotated[str, Field(title="Body")]
    intent: Annotated[Literal[InteractionIntent.CHOOSE_ONE], Field(title="Intent")]
    options: Annotated[list[ChoiceOption], Field(min_length=2, title="Options")]
    question: Annotated[str, Field(min_length=1, title="Question")]
    title: Annotated[str, Field(min_length=1, title="Title")]


class SelectedValue(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Selected Value")]


class ChooseOneResponse(BaseModel):
    """
    One option, free text, or both; never neither.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    custom_text: Annotated[str, Field(title="Custom Text")] = ""
    intent: Annotated[Literal[InteractionIntent.CHOOSE_ONE], Field(title="Intent")]
    selected_value: Annotated[SelectedValue | None, Field(title="Selected Value")] = (
        None
    )


class ScopeEnum(StrEnum):
    CONTEXT = "context"


class Scope(RootModel[ScopeEnum | None]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[ScopeEnum | None, Field(title="Scope")] = None


class StdinSecret(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Stdin Secret")]


class CommandOperation(StrEnum):
    """
    Which one-shot Shell operation a command card asks for.
    """

    EXTERNAL = "external"
    SUDO = "sudo"


class CommandRunsAs(StrEnum):
    """
    The identity a command runs as: the person's own account, or root.
    """

    PERSON = "person"
    ROOT = "root"


class CommandScriptSource(StrEnum):
    """
    Where a command's script is: piped on standard input, or an argument.
    """

    STDIN = "stdin"
    ARGUMENT = "argument"


class InputDigest(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Input Digest")]


class CommandSelector(BaseModel):
    """
    The command one leaving runs: its argv in one directory, as whom.

    ``elevated`` is a command run as root. Nothing but its exact item ever
    covers an elevated command. ``input_digest`` identifies what the command
    reads on standard input, so a grant of one script piped to an interpreter
    is not a grant of another one.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    argv: Annotated[list[str], Field(min_length=1, title="Argv")]
    cwd: Annotated[str, Field(min_length=1, title="Cwd")]
    elevated: Annotated[bool, Field(title="Elevated")] = False
    input_digest: Annotated[InputDigest | None, Field(title="Input Digest")] = None


class ConfirmationRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    allow_comment: Annotated[bool, Field(title="Allow Comment")] = True
    body: Annotated[str, Field(title="Body")]
    cancel_label: Annotated[str | None, Field(title="Cancel Label")] = None
    comment_placeholder: Annotated[str, Field(title="Comment Placeholder")] = ""
    intent: Annotated[Literal[InteractionIntent.CONFIRMATION], Field(title="Intent")]
    title: Annotated[str, Field(min_length=1, title="Title")]


class ConfirmationResponse(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    comment: Annotated[str, Field(title="Comment")] = ""
    confirmed: Annotated[bool, Field(title="Confirmed")]
    intent: Annotated[Literal[InteractionIntent.CONFIRMATION], Field(title="Intent")]


class DurationMs(RootModel[float]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[float, Field(ge=0.0, title="Duration Ms")]


class Folder(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Folder")]


class ContextCreated(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    message_cursor: Annotated[str, Field(title="Message Cursor")]


class Name(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(max_length=80, min_length=1, title="Name")]


class ContextExecutionStatus(StrEnum):
    IDLE = "idle"
    WORKING = "working"
    WAITING = "waiting"
    PAUSED = "paused"
    FAILED = "failed"


class ContextGoalErrorCode(StrEnum):
    RUN_FAILURE = "run_failure"
    INFRA_FAILURE = "infra_failure"
    LIMIT_KILLED = "limit_killed"


class ContextGoalStatus(StrEnum):
    PENDING = "pending"
    RETURNED = "returned"
    FAILED = "failed"
    CLOSED = "closed"


class ContextLifecycle(StrEnum):
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"


class Goal(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Goal")]


class ContextMetadataPatchRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]
    goal: Annotated[Goal | None, Field(title="Goal")] = None
    title: Annotated[Title | None, Field(title="Title")] = None


class ContextPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.CONTEXT], Field(title="Kind")] = (
        PermissionObjectKind.CONTEXT
    )


class ContextTitleSource(StrEnum):
    UNKNOWN = "unknown"
    AUTO = "auto"
    MANUAL = "manual"


class CostBasis(StrEnum):
    """
    How a reported cost was obtained.

    A price-table figure and a local estimate answer different questions and
    must never be summed as one number. NONE means the cost is unknown, which
    is not the same as a cost of zero.
    """

    NONE = "none"
    PRICE_TABLE = "price_table"
    ESTIMATED = "estimated"


class DataPlaneContentRoot(StrEnum):
    """
    The roots a declared path may be resolved against.

    Both are inside the Job. A declaration names a root rather than an absolute
    location so a path can never address anything the Job does not own.
    """

    CONTEXT_SHARED = "context_shared"
    RUN_WORKDIR = "run_workdir"


class EscalationKind(StrEnum):
    """
    One of the five ways an action leaves the sandbox.
    """

    WRITE_OUTSIDE = "write-outside"
    READ_PROTECTED = "read-protected"
    SHELL_EXTERNAL = "shell-external"
    PLUGIN_CHANGE = "plugin-change"
    NETWORK = "network"


class EventMsgExecutionView(BaseModel):
    """
    The Context a message action addresses through canonical input admission.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[EventActionKind.MSG], Field(title="Kind")] = (
        EventActionKind.MSG
    )
    owner_context_id: Annotated[str, Field(min_length=1, title="Owner Context Id")]


class EventScheduleOccurrenceView(BaseModel):
    """
    One future timer occurrence projected from the current Context schedule.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    event_id: Annotated[str, Field(min_length=1, title="Event Id")]
    owner_context_id: Annotated[str, Field(min_length=1, title="Owner Context Id")]
    scheduled_at: Annotated[float, Field(title="Scheduled At")]


class EventSourceRuntimeStatus(StrEnum):
    READY = "ready"
    STARTING = "starting"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class EventSubscriptionOrigin(StrEnum):
    """
    Who set a subscription up: an Agent's own call, or the runtime for it.
    """

    AGENT = "agent"
    RUNTIME = "runtime"


class EventSubscriptionStatus(StrEnum):
    """
    Public lifecycle of one retained event subscription.
    """

    ACTIVE = "active"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class ExecutionEnvironmentBoundary(StrEnum):
    SANDBOX = "sandbox"
    HOST = "host"
    ELEVATED = "elevated"


class Cwd(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Cwd")]


class ExecutionEnvironmentPermissionObject(BaseModel):
    """
    Where a process runs and as whom; for one command, also that command.

    A one-shot command outside the sandbox names its exact ``argv`` and
    ``cwd``, so a grant of it is a grant of that command and not of every
    command run there. ``input_digest`` identifies what it reads on standard
    input, so a grant of one piped script is not a grant of another.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    argv: Annotated[list[str], Field(title="Argv")] = Field(default_factory=list)
    boundary: ExecutionEnvironmentBoundary
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    cwd: Annotated[Cwd | None, Field(title="Cwd")] = None
    input_digest: Annotated[InputDigest | None, Field(title="Input Digest")] = None
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.EXECUTION_ENVIRONMENT], Field(title="Kind")
    ] = PermissionObjectKind.EXECUTION_ENVIRONMENT
    principal_identity: Annotated[str, Field(min_length=1, title="Principal Identity")]


class FileAccess(StrEnum):
    """
    The explicit filesystem authority for a filesystem path.
    """

    READ_ONLY = "read_only"
    READ_WRITE = "read_write"


class FileChangeKind(StrEnum):
    """
    What a watched path did.

    A rename inside a watched root is a deletion of the old name and a creation
    of the new one. There is no `moved`: whether a rename could be reported as
    one depended on the watch boundary happening to contain both of its ends,
    so it was never a uniform observation.
    """

    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"


class FileEventSource(BaseModel):
    """
    Watch one directory, for paths below it matching its patterns.

    `root` names which of the Context's filesystem roots the patterns resolve
    against, in the same vocabulary a resident-content declaration uses. It
    defaults to the workspace. `directory` instead names a directory outside
    the Context's roots; the patterns then resolve against it and `root` is
    not read. The Task constructor expands `~` in its own logical environment;
    raw Host or SDK paths must be absolute. Preparation retains the actual
    directory and its canonical namespace, requested spelling and verified
    aliases. Registration and every observation use current object authority;
    a replaced path cannot redirect the retained source.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    changes: Annotated[list[FileChangeKind], Field(title="Changes")] = [
        FileChangeKind.CREATED,
        FileChangeKind.MODIFIED,
        FileChangeKind.DELETED,
    ]
    directory: Annotated[str | None, Field(title="Directory")] = None
    kind: Annotated[Literal[EventSourceKind.FILE], Field(title="Kind")] = (
        EventSourceKind.FILE
    )
    paths: Annotated[list[str], Field(title="Paths")]
    recursive: Annotated[bool, Field(title="Recursive")] = True
    root: DataPlaneContentRoot = DataPlaneContentRoot.RUN_WORKDIR


class FileEventValue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    change: FileChangeKind
    kind: Annotated[Literal[EventSourceKind.FILE], Field(title="Kind")] = (
        EventSourceKind.FILE
    )
    occurred_at: Annotated[float, Field(ge=0.0, title="Occurred At")]
    path: Annotated[str, Field(min_length=1, title="Path")]


class FilesystemNamespace(StrEnum):
    HOST = "host"
    TASK = "task"


class FilesystemObjectExtent(StrEnum):
    EXACT = "exact"
    DIRECTORY = "directory"


class OwnerContextId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Owner Context Id")]


class FilesystemPermissionObject(BaseModel):
    """
    One actual filesystem identity with an explicit containment extent.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.FILESYSTEM], Field(title="Kind")] = (
        PermissionObjectKind.FILESYSTEM
    )
    namespace: FilesystemNamespace
    owner_context_id: Annotated[OwnerContextId | None, Field(title="Owner Context Id")]
    path: Annotated[str, Field(min_length=1, title="Path")]


class FilesystemRoot(StrEnum):
    WORKSPACE = "workspace"
    USER = "user"
    AGENT = "agent"


class FilesystemRootView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    access: FileAccess
    root: FilesystemRoot


class FilesystemRootsView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    cursor: Annotated[str, Field(title="Cursor")]
    observed_at: Annotated[float, Field(ge=0.0, title="Observed At")]
    roots: Annotated[list[FilesystemRootView], Field(title="Roots")]


class GrantExtent(StrEnum):
    """
    How far one grant reaches from what it names.

    ``exact`` is the item itself. ``containing`` also reaches what lies under
    it: a path's descendants by whole path components, every port of a host,
    or every command whose argv starts with these whole arguments in the same
    directory.
    """

    EXACT = "exact"
    CONTAINING = "containing"


class InitialChannelHistoryRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class InitialMessageRole(StrEnum):
    USER = "user"


class InitialUserMessage(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    content: Annotated[str, Field(title="Content")]
    role: InitialMessageRole = InitialMessageRole.USER


class InputAnswer(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    field_key: Annotated[str, Field(min_length=1, title="Field Key")]
    value: Annotated[str, Field(title="Value")]


class InputField(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    default: Annotated[str, Field(title="Default")] = ""
    description: Annotated[str, Field(title="Description")] = ""
    key: Annotated[str, Field(min_length=1, title="Key")]
    label: Annotated[str, Field(min_length=1, title="Label")]
    multiline: Annotated[bool, Field(title="Multiline")] = False
    required: Annotated[bool, Field(title="Required")] = True


class InteractionDeliveryErrorView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    category: Annotated[str, Field(title="Category")]
    detail: Annotated[str, Field(title="Detail")]


class InteractionRequestLifecycleState(StrEnum):
    DELIVERY_PENDING = "delivery_pending"
    AWAITING_RESPONSE = "awaiting_response"
    ANSWERED = "answered"
    DELIVERY_FAILED = "delivery_failed"
    INVALID = "invalid"
    UNANSWERABLE = "unanswerable"
    POLICY_REFUSED = "policy_refused"


class InteractionRequestLifecycleView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    delivery_id: Annotated[str, Field(title="Delivery Id")] = ""
    error: InteractionDeliveryErrorView | None = None
    provider_message_id: Annotated[str, Field(title="Provider Message Id")] = ""
    state: InteractionRequestLifecycleState


class InteractionResult(BaseModel):
    """
    Committed interaction response identity and retained summary fields.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    count: Annotated[int | None, Field(title="Count")] = None
    decision: Annotated[str | None, Field(title="Decision")] = None
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]
    name: Annotated[str | None, Field(title="Name")] = None
    selected_value: Annotated[str | None, Field(title="Selected Value")] = None
    status: Annotated[str, Field(title="Status")]


class JsonObject(RootModel[dict[str, Any]]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: dict[str, Any]


class JsonScalar(RootModel[bool | int | float | str | None]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: bool | int | float | str | None


class LocaleText(BaseModel):
    """
    The text one locale reads.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    locale: Annotated[str, Field(title="Locale")]
    text: Annotated[str, Field(title="Text")]


class MCPTextValue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[ConfigValueKind.TEXT], Field(title="Kind")] = (
        ConfigValueKind.TEXT
    )
    value: Annotated[str, Field(title="Value")]


class MarkChannelSeenRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    through_message_id: Annotated[str, Field(min_length=1, title="Through Message Id")]


class McpTransport(StrEnum):
    """
    Canonical MCP transport vocabulary shared by package and OAuth ports.
    """

    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable-http"
    SSE = "sse"


class MessageReceipt(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]


class ReplyToMessageId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Reply To Message Id")]


class MessagingCounterpartKind(StrEnum):
    EMAIL = "email"
    CHAT = "chat"


class MsgActionSpec(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[EventActionKind.MSG], Field(title="Kind")] = (
        EventActionKind.MSG
    )
    text: Annotated[str, Field(title="Text")]


class NetworkNamespace(StrEnum):
    HOST = "host"
    TASK = "task"


class NodeKind(StrEnum):
    FILE = "file"
    DIR = "dir"


class OpaqueSecretRef(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[ConfigValueKind.OPAQUE_SECRET_REF], Field(title="Kind")] = (
        ConfigValueKind.OPAQUE_SECRET_REF
    )
    name: Annotated[str, Field(min_length=1, title="Name")]


class OperationOutcome(StrEnum):
    """
    The closed set of ways one operation can end.

    Single vocabulary for every surface that names an ending: the durable
    ledger record, the recorded wire union an Agent reads back, the readiness
    fact a parked Handle owner resumes on, and the terminal Command that
    commits it. ``OUTCOME_UNKNOWN`` is the only ending that leaves the external
    effect possibly applied, so it is the only one a retry can duplicate.
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    OUTCOME_UNKNOWN = "outcome_unknown"


class OperationPhase(StrEnum):
    """
    Where one operation stands in its durable lifecycle.

    A phase says nothing about how the operation ended; ``OperationOutcome``
    answers that and is absent until ``SETTLED``. ``REQUEST_COMMITTED`` also
    means no effect was dispatched, and ``EXECUTING`` means one may have run.
    """

    REQUEST_COMMITTED = "request_committed"
    EXECUTING = "executing"
    SETTLED = "settled"


class PermissionLevel(StrEnum):
    NONE = "none"
    READ = "read"
    READ_WRITE = "read_write"


class PermissionRuleLifetime(StrEnum):
    CONTINUING = "continuing"
    TASK = "task"


class PluginBindingPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.PLUGIN_BINDING], Field(title="Kind")
    ] = PermissionObjectKind.PLUGIN_BINDING
    package_name: Annotated[str, Field(min_length=1, title="Package Name")]


class PluginCatalogPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    catalog_identity: Annotated[str, Field(min_length=1, title="Catalog Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.PLUGIN_CATALOG], Field(title="Kind")
    ] = PermissionObjectKind.PLUGIN_CATALOG


class PluginRequestAction(StrEnum):
    INSTALL = "install"
    ENABLE = "enable"


class PluginRequestSource(StrEnum):
    """
    Where the package an approval asks for comes from.
    """

    WORKSPACE = "workspace"
    LIBRARY = "library"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"


class PublicContextControlRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]


class ParentContextId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Parent Context Id")]


class PublicContextListItem(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    goal: Annotated[str, Field(title="Goal")]
    layer: AgentRole
    lifecycle: ContextLifecycle
    parent_context_id: Annotated[
        ParentContextId | None, Field(title="Parent Context Id")
    ]
    title: Annotated[str | None, Field(title="Title")]


class PublicContextListView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    items: Annotated[list[PublicContextListItem], Field(title="Items")]


class PublicContextSchedulingView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    control_revision: Annotated[int, Field(ge=0, title="Control Revision")]
    goal_status: ContextGoalStatus
    status: ContextExecutionStatus


class PublicDamagedWorkspaceDeleteRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    acknowledge_retained_private_backup: Annotated[
        bool, Field(title="Acknowledge Retained Private Backup")
    ]
    confirmed_workspace_id: Annotated[
        str, Field(min_length=1, title="Confirmed Workspace Id")
    ]


class DeletedContextId(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1)]


class PublicWorkspaceArchiveRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]


class PublicWorkspaceDeleteRequest(BaseModel):
    """
    Delete a closed workspace and its whole subtree; the body carries nothing.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )


class PublicWorkspaceDeletionPhase(StrEnum):
    DELETED = "deleted"


class PublicWorkspaceDeletionView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    deleted_context_ids: Annotated[
        list[DeletedContextId], Field(title="Deleted Context Ids")
    ]
    phase: PublicWorkspaceDeletionPhase = PublicWorkspaceDeletionPhase.DELETED
    workspace_id: Annotated[str, Field(min_length=1, title="Workspace Id")]


class PublicWorkspaceLifecycleView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    cursor: Annotated[str, Field(title="Cursor")]
    lifecycle: ContextLifecycle
    revision: Annotated[int, Field(ge=0, title="Revision")]
    workspace_id: Annotated[str, Field(min_length=1, title="Workspace Id")]


class PublicWorkspaceListItem(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    cursor: Annotated[str, Field(title="Cursor")]
    goal: Annotated[str, Field(title="Goal")]
    lifecycle: ContextLifecycle
    revision: Annotated[int, Field(ge=0, title="Revision")]
    title: Annotated[str | None, Field(title="Title")]
    workspace_id: Annotated[str, Field(min_length=1, title="Workspace Id")]


class PublicWorkspaceListView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    items: Annotated[list[PublicWorkspaceListItem], Field(title="Items")]


class PublicWorkspaceRestoreRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]


class PythonEnvironmentPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    environment_identity: Annotated[
        str, Field(min_length=1, title="Environment Identity")
    ]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.PYTHON_ENVIRONMENT], Field(title="Kind")
    ] = PermissionObjectKind.PYTHON_ENVIRONMENT


class PythonValueRef(BaseModel):
    """
    Opaque durable identity stored by canonical state and Messages.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    python_value_id: Annotated[
        str, Field(pattern="^[0-9a-f]{64}$", title="Python Value Id")
    ]


class RemoteProblemBudget(StrEnum):
    WORK = "work"
    STREAM = "stream"


class RemoteProblemKind(StrEnum):
    VALIDATION = "validation"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONTEXT_DELETED = "context_deleted"
    CONFLICT = "conflict"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    INTERNAL = "internal"


class RenameChannelRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    name: Annotated[str, Field(min_length=1, title="Name")]


class RequestValidationIssue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    category: Annotated[str, Field(min_length=1, title="Category")]
    location: Annotated[list[str | int], Field(title="Location")]


class ResourceAttachment(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    name: Annotated[str, Field(min_length=1, title="Name")]
    resource_id: Annotated[str, Field(min_length=1, title="Resource Id")]


class ResourceUploadResponse(BaseModel):
    """
    Public upload result containing only immutable Resource identity.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    filename: Annotated[str, Field(title="Filename")]
    resource_id: Annotated[str, Field(min_length=1, title="Resource Id")]


class RunInteractionMode(StrEnum):
    """
    Whether a one-shot Run may wait for a human interaction.
    """

    INTERACTIVE = "interactive"
    NON_INTERACTIVE = "non_interactive"


class RuntimeResourcePermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.RUNTIME_RESOURCE], Field(title="Kind")
    ] = PermissionObjectKind.RUNTIME_RESOURCE
    resource_identity: Annotated[str, Field(min_length=1, title="Resource Identity")]
    resource_kind: Annotated[str, Field(min_length=1, title="Resource Kind")]


class SandboxMode(StrEnum):
    """
    The filesystem boundary of a run.

    ``read-only`` and ``workspace-write`` read any file except protected paths.
    ``read-only`` writes the agentdir and temporary directory. ``workspace-write``
    also writes the workspace and the Personal directory. ``full-access`` runs
    with no sandbox. An operating-system sandbox that cannot be built is not a
    mode: the run warns and continues, and these write-scope checks remain.
    """

    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_ACCESS = "full-access"


class SecretField(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    description: Annotated[str, Field(title="Description")] = ""
    key: Annotated[str, Field(min_length=1, title="Key")]
    label: Annotated[str, Field(min_length=1, title="Label")]
    required: Annotated[bool, Field(title="Required")] = True


class SecretReferenceAnswer(BaseModel):
    """
    Opaque secret-backend evidence; plaintext never enters a Message.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    field_key: Annotated[str, Field(min_length=1, title="Field Key")]
    secret_name: Annotated[str, Field(min_length=1, title="Secret Name")]
    secret_revision: Annotated[str, Field(min_length=1, title="Secret Revision")]


class SpawnActionView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[EventActionKind.SPAWN], Field(title="Kind")] = (
        EventActionKind.SPAWN
    )


class SpawnHoldReason(StrEnum):
    CONSECUTIVE_FAILURES = "consecutive_failures"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NO_PROGRESS = "no_progress"


class Subscription(RootModel[str]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[str, Field(min_length=1, title="Subscription")]


class SubscriptionSourceKind(StrEnum):
    """
    What a subscription a card asks for observes.
    """

    FILE = "file"
    SCHEDULED_COMMAND = "scheduled_command"


class TimerAtSource(BaseModel):
    """
    Fire once at one absolute instant.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    fire_at: Annotated[float, Field(title="Fire At")]
    kind: Annotated[Literal[EventSourceKind.TIMER], Field(title="Kind")] = (
        EventSourceKind.TIMER
    )
    schedule: Annotated[Literal[TimerScheduleKind.AT], Field(title="Schedule")] = (
        TimerScheduleKind.AT
    )


class TimerCronSource(BaseModel):
    """
    Re-arm at each instant one cron expression names.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    cron_expr: Annotated[str, Field(title="Cron Expr")]
    kind: Annotated[Literal[EventSourceKind.TIMER], Field(title="Kind")] = (
        EventSourceKind.TIMER
    )
    max_fires: Annotated[int, Field(ge=1, title="Max Fires")]
    schedule: Annotated[Literal[TimerScheduleKind.CRON], Field(title="Schedule")] = (
        TimerScheduleKind.CRON
    )
    timezone_name: Annotated[str | None, Field(title="Timezone Name")] = None


class TimerEventValue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    fire_ordinal: Annotated[int, Field(ge=1, title="Fire Ordinal")]
    fired_at: Annotated[float, Field(ge=0.0, title="Fired At")]
    kind: Annotated[Literal[EventSourceKind.TIMER], Field(title="Kind")] = (
        EventSourceKind.TIMER
    )
    schedule_id: Annotated[str, Field(min_length=1, title="Schedule Id")]


class TimerEverySource(BaseModel):
    """
    Re-arm one interval after each scheduled instant, for a positive fire bound.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[EventSourceKind.TIMER], Field(title="Kind")] = (
        EventSourceKind.TIMER
    )
    max_fires: Annotated[int, Field(ge=1, title="Max Fires")]
    schedule: Annotated[Literal[TimerScheduleKind.EVERY], Field(title="Schedule")] = (
        TimerScheduleKind.EVERY
    )
    seconds: Annotated[float, Field(title="Seconds")]


class CacheWriteInputTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Cache Write Input Tokens")]


class CachedInputTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Cached Input Tokens")]


class InputTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Input Tokens")]


class OutputTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Output Tokens")]


class ReasoningTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Reasoning Tokens")]


class TotalTokens(RootModel[int]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[int, Field(ge=0, title="Total Tokens")]


class UsageMetrics(BaseModel):
    """
    Token usage and cost returned by one provider call or aggregate.

    input_tokens counts every input token including the cached ones, so a
    cache-hit rate is comparable across providers. Adapters convert to this
    convention at their boundary.

    Every token field is ``None`` when a provider did not report it, or when
    this adapter does not collect it -- distinct from an explicit provider-
    reported ``0``. No adapter may substitute an estimate for a missing count.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    cache_write_input_tokens: Annotated[
        CacheWriteInputTokens | None, Field(title="Cache Write Input Tokens")
    ] = None
    cached_input_tokens: Annotated[
        CachedInputTokens | None, Field(title="Cached Input Tokens")
    ] = None
    cost_basis: CostBasis = CostBasis.NONE
    input_tokens: Annotated[InputTokens | None, Field(title="Input Tokens")] = None
    output_tokens: Annotated[OutputTokens | None, Field(title="Output Tokens")] = None
    reasoning_tokens: Annotated[
        ReasoningTokens | None, Field(title="Reasoning Tokens")
    ] = None
    total_cost: Annotated[float, Field(ge=0.0, title="Total Cost")] = 0.0
    total_tokens: Annotated[TotalTokens | None, Field(title="Total Tokens")] = None


class WebRequestAction(BaseModel):
    """
    The method and URL of one web request, as the Agent wrote them.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[PermissionActionKind.WEB_REQUEST], Field(title="Kind")] = (
        PermissionActionKind.WEB_REQUEST
    )
    method: Annotated[str, Field(min_length=1, title="Method")]
    url: Annotated[str, Field(min_length=1, title="Url")]


class WebhookEventSourceView(BaseModel):
    """
    Public webhook source view carrying the URL its calls arrive on.

    ``ingress_url`` is derived per read from the instance's published base URL
    and the registered ingress route; it is never persisted, because a stored
    copy would outlive both.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    condition: CelCondition | None = None
    endpoint_id: Annotated[str, Field(title="Endpoint Id")]
    ingress_url: Annotated[str, Field(title="Ingress Url")]
    kind: Annotated[Literal[EventSourceKind.WEBHOOK], Field(title="Kind")] = (
        EventSourceKind.WEBHOOK
    )


class WebhookHeader(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    name: Annotated[str, Field(min_length=1, title="Name")]
    value: Annotated[str, Field(title="Value")]


class WholeFileDiff(BaseModel):
    """
    Whole-file before and after text of one captured write.

    `old_text` is `None` only when the captured write's before-state is a
    genuine "no prior file" (never a stand-in for "unknown").
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    new_text: Annotated[str, Field(title="New Text")]
    old_text: Annotated[str | None, Field(title="Old Text")]
    path: Annotated[str, Field(title="Path")]


class WorkItemEventPhase(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class WorkItemEventSource(BaseModel):
    """
    Observe the next terminal transition of one local WorkItem.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[EventSourceKind.WORK_ITEM], Field(title="Kind")] = (
        EventSourceKind.WORK_ITEM
    )
    work_item_id: Annotated[str, Field(min_length=1, title="Work Item Id")]


class WorkItemEventValue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    attachments: Annotated[list[str], Field(title="Attachments")] = Field(
        default_factory=list
    )
    kind: Annotated[Literal[EventSourceKind.WORK_ITEM], Field(title="Kind")] = (
        EventSourceKind.WORK_ITEM
    )
    occurred_at: Annotated[float, Field(ge=0.0, title="Occurred At")]
    phase: WorkItemEventPhase
    terminal_message_id: Annotated[
        str, Field(min_length=1, title="Terminal Message Id")
    ]
    work_item_id: Annotated[str, Field(min_length=1, title="Work Item Id")]


class WriteContentCaptureStatus(StrEnum):
    """
    Why a captured write's before/after side does or does not carry text.

    Applies independently to the before side and the after side of one
    `CapturedFileWrite`. `ABSENT` is a genuine fact (no prior file; or the
    path no longer names a file after the write) and is never used to stand
    in for a capture failure -- `OVER_THRESHOLD`/`NOT_UTF8` name that
    separately, so "no prior file" stays distinguishable from "before-content
    could not be captured".
    """

    CAPTURED = "captured"
    ABSENT = "absent"
    OVER_THRESHOLD = "over_threshold"
    NOT_UTF8 = "not_utf8"
    NOT_A_REGULAR_FILE = "not_a_regular_file"


class Upload(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    file: Annotated[
        str,
        Field(
            json_schema_extra={"contentMediaType": "application/octet-stream"},
            title="File",
        ),
    ]


class AlwaysAllowEntry(BaseModel):
    """
    One grant of a leaving: a stored Always allow, or a task or once grant.

    ``target`` is the path, ``host:port``, host, package name or command text
    the grant names. A command grant also carries its typed ``command``; it
    is what a command is matched against.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    command: CommandSelector | None = None
    extent: GrantExtent = GrantExtent.EXACT
    kind: EscalationKind
    target: Annotated[str, Field(min_length=1, title="Target")]


class ApprovalRuleChange(BaseModel):
    """
    One explicit edit of the rule that is actually blocking the object.

    A positive approval button does not carry this. The operator names the
    writer, the rule, and the revision they saw. ``acknowledged_broader`` is
    required when that rule also covers other objects or Contexts.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    acknowledged_broader: Annotated[bool, Field(title="Acknowledged Broader")] = False
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    rule_id: Annotated[str, Field(min_length=1, title="Rule Id")]
    writer_context_id: Annotated[str, Field(min_length=1, title="Writer Context Id")]


class AuthorizationReviewReceipt(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    revision: Annotated[int, Field(ge=0, title="Revision")]
    rule_id: Annotated[str, Field(title="Rule Id")]
    status: AuthorizationReviewStatus = AuthorizationReviewStatus.OK
    writer_context_id: Annotated[str, Field(min_length=1, title="Writer Context Id")]


class CapturedFileChange(BaseModel):
    """
    One path's classified change fact; a `WholeFileDiff` only sometimes.

    `operation_ids` is the recorded Operation(s) this change fact is a
    projection of. `no_diff_reason` is set only for `CHANGE_NO_DIFF`: the
    `WriteContentCaptureStatus` responsible, or `None` for a record its
    producer does not recognize. Always `None` for `DIFF`.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    diff: WholeFileDiff | None = None
    kind: CapturedFileChangeKind
    no_diff_reason: WriteContentCaptureStatus | None = None
    operation_ids: Annotated[
        list[OperationId], Field(title="Operation Ids", validate_default=True)
    ] = Field(default_factory=list)
    path: Annotated[str, Field(title="Path")]


class Channel(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    created_at: Annotated[float, Field(title="Created At")]
    first_unread_message_id: Annotated[
        FirstUnreadMessageId | None, Field(title="First Unread Message Id")
    ] = None
    has_active_run: Annotated[bool, Field(title="Has Active Run")] = False
    is_default: Annotated[bool, Field(title="Is Default")] = False
    last_at: Annotated[float | None, Field(title="Last At")] = None
    last_message: ChannelLastMessageView | None = None
    member_count: Annotated[int, Field(title="Member Count")] = 0
    members: Annotated[
        list[ChannelParticipant], Field(title="Members", validate_default=True)
    ] = Field(default_factory=list)
    message_count: Annotated[int, Field(title="Message Count")] = 0
    name: Annotated[str, Field(title="Name")] = ""
    pending_request_count: Annotated[int, Field(title="Pending Request Count")] = 0
    source_context_ids: Annotated[
        list[SourceContextId], Field(title="Source Context Ids", validate_default=True)
    ] = Field(default_factory=list)
    unread_count: Annotated[int, Field(title="Unread Count")] = 0


class ChannelListResponse(RootModel[list[Channel]]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[list[Channel], Field(title="ChannelListResponse")]


class ChannelMessageReplyParentView(BaseModel):
    """
    What a Message answers, stated where the answer is read.

    A consumer cannot be asked to find the parent among the pages it happens to
    hold: an older reply's parent is routinely outside all of them.
    """

    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]
    preview: Annotated[str, Field(max_length=512, min_length=1, title="Preview")]
    sender_identity: ChannelSenderIdentity


class CodeActionSpec(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    arguments_excerpt: Annotated[str | None, Field(title="Arguments Excerpt")] = None
    arguments_ref: PythonValueRef
    kind: Annotated[Literal[EventActionKind.CODE], Field(title="Kind")] = (
        EventActionKind.CODE
    )
    name: Annotated[str, Field(title="Name")]
    program: Annotated[str, Field(title="Program")]


class CollectInputRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    body: Annotated[str, Field(title="Body")]
    fields: Annotated[list[InputField], Field(min_length=1, title="Fields")]
    intent: Annotated[Literal[InteractionIntent.COLLECT_INPUT], Field(title="Intent")]
    submit_label: Annotated[str, Field(title="Submit Label")] = ""
    title: Annotated[str, Field(min_length=1, title="Title")]


class CollectInputResponse(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    answers: Annotated[
        list[InputAnswer], Field(title="Answers", validate_default=True)
    ] = Field(default_factory=list)
    comment: Annotated[str, Field(title="Comment")] = ""
    intent: Annotated[Literal[InteractionIntent.COLLECT_INPUT], Field(title="Intent")]
    rejected: Annotated[bool, Field(title="Rejected")] = False


class CollectSecretRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    body: Annotated[str, Field(title="Body")]
    fields: Annotated[list[SecretField], Field(min_length=1, title="Fields")]
    intent: Annotated[Literal[InteractionIntent.COLLECT_SECRET], Field(title="Intent")]
    proposed_scope: Annotated[
        Literal[OwnerScopeKind.CONTEXT], Field(title="Proposed Scope")
    ] = OwnerScopeKind.CONTEXT
    submit_label: Annotated[str, Field(title="Submit Label")] = ""
    title: Annotated[str, Field(min_length=1, title="Title")]


class CollectSecretResponse(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    answers: Annotated[
        list[SecretReferenceAnswer], Field(title="Answers", validate_default=True)
    ] = Field(default_factory=list)
    comment: Annotated[str, Field(title="Comment")] = ""
    intent: Annotated[Literal[InteractionIntent.COLLECT_SECRET], Field(title="Intent")]
    rejected: Annotated[bool, Field(title="Rejected")] = False
    scope: Annotated[Scope | None, Field(title="Scope")] = None


class CommandScript(BaseModel):
    """
    The script or input text a command runs, as its card shows it.

    ``line_count`` counts the whole text. A text longer than
    ``COMMAND_SCRIPT_SHOWN_CHARACTERS`` keeps its beginning, and
    ``omitted_characters`` says how much of the end the card leaves out.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    line_count: Annotated[int, Field(ge=1, title="Line Count")]
    omitted_characters: Annotated[int, Field(ge=0, title="Omitted Characters")] = 0
    source: CommandScriptSource
    text: Annotated[str, Field(min_length=1, title="Text")]


class ContextFileWrite(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    change: CapturedFileChange
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    step_seq: Annotated[int, Field(ge=0, title="Step Seq")]
    terminal_at: Annotated[float, Field(ge=0.0, title="Terminal At")]


class ContextGoalError(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    cause_type: Annotated[str | None, Field(title="Cause Type")] = None
    code: ContextGoalErrorCode
    message: Annotated[str, Field(title="Message")]
    provider_category: Annotated[str | None, Field(title="Provider Category")] = None
    provider_code: Annotated[str | None, Field(title="Provider Code")] = None


class ContextGoalResult(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    error: ContextGoalError | None = None
    output: Any | None = None
    status: ContextGoalStatus
    usage: UsageMetrics


class ContextMetadataView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    goal: Annotated[str, Field(title="Goal")]
    revision: Annotated[int, Field(ge=0, title="Revision")]
    title: Annotated[str, Field(min_length=1, title="Title")]
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN


class ContextPendingInteraction(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    body: Annotated[str, Field(title="Body")] = ""
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    intent: InteractionIntent
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]
    title: Annotated[str, Field(min_length=1, title="Title")]


class EventCancellation(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    event_id: Annotated[str, Field(min_length=1, title="Event Id")]
    status: EventSubscriptionStatus


class EventCodeExecutionView(BaseModel):
    """
    The durable Operation this fire started.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    error: Annotated[str | None, Field(title="Error")] = None
    kind: Annotated[Literal[EventActionKind.CODE], Field(title="Kind")] = (
        EventActionKind.CODE
    )
    operation_id: Annotated[str | None, Field(title="Operation Id")] = None
    phase: OperationPhase | None = None


class EventLastRunView(BaseModel):
    """
    The latest run a spawn subscription started.

    ``outcome`` is absent while the run has not ended; ``exit_code`` is the
    command's exit status when it ran to an end.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    exit_code: Annotated[int | None, Field(title="Exit Code")] = None
    fired_at: Annotated[float, Field(title="Fired At")]
    outcome: OperationOutcome | None = None


class EventScheduleListResponse(RootModel[list[EventScheduleOccurrenceView]]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[
        list[EventScheduleOccurrenceView], Field(title="EventScheduleListResponse")
    ]


class EventSpawnExecutionView(BaseModel):
    """
    The command a spawn fire ran.

    ``exit_code`` is the command's exit status once it ran to an end, and
    ``stderr_line`` the first non-empty line it wrote to standard error.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    error: Annotated[str | None, Field(title="Error")] = None
    exit_code: Annotated[int | None, Field(title="Exit Code")] = None
    kind: Annotated[Literal[EventActionKind.SPAWN], Field(title="Kind")] = (
        EventActionKind.SPAWN
    )
    operation_id: Annotated[str | None, Field(title="Operation Id")] = None
    phase: OperationPhase | None = None
    selected: Annotated[bool, Field(title="Selected")]
    stderr_line: Annotated[str | None, Field(title="Stderr Line")] = None


class FileTreeNode(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    kind: NodeKind
    modified_at: Annotated[str | None, Field(title="Modified At")] = None
    name: Annotated[str, Field(title="Name")]
    path: Annotated[str, Field(title="Path")]
    size: Annotated[int | None, Field(title="Size")] = None


class FilesystemTreeView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    cursor: Annotated[str, Field(title="Cursor")]
    nodes: Annotated[list[FileTreeNode], Field(title="Nodes")]
    observed_at: Annotated[float, Field(ge=0.0, title="Observed At")]


class IMProfileOwner(BaseModel):
    """
    The actual Instance administration or Context execution owner of an IM profile.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    owner_id: Annotated[str, Field(title="Owner Id")]
    scope: OwnerScopeKind


class InitialChannelHistoryMessage(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    content: Annotated[str, Field(min_length=1, title="Content")]
    role: InitialChannelHistoryRole


class McpServerPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    endpoint_identity: Annotated[str, Field(min_length=1, title="Endpoint Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.MCP_SERVER], Field(title="Kind")] = (
        PermissionObjectKind.MCP_SERVER
    )
    name: Annotated[str, Field(min_length=1, title="Name")]
    owner: IMProfileOwner


class McpUrlUserinfo(BaseModel):
    """
    Explicit public text or opaque bindings for URL authority components.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    password: Annotated[
        MCPTextValue | OpaqueSecretRef | None, Field(title="Password")
    ] = None
    username: Annotated[
        MCPTextValue | OpaqueSecretRef | None, Field(title="Username")
    ] = None


class MessageRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    attachments: Annotated[
        list[ResourceAttachment], Field(title="Attachments", validate_default=True)
    ] = Field(default_factory=list)
    message: Annotated[str, Field(min_length=1, title="Message")]
    reply_to_message_id: Annotated[
        ReplyToMessageId | None, Field(title="Reply To Message Id")
    ] = None


class MessagingAccountPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    account_identity: Annotated[str, Field(min_length=1, title="Account Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.MESSAGING_ACCOUNT], Field(title="Kind")
    ] = PermissionObjectKind.MESSAGING_ACCOUNT
    owner: IMProfileOwner
    platform: Annotated[str, Field(min_length=1, title="Platform")]
    profile_name: Annotated[str, Field(min_length=1, title="Profile Name")]
    service_identity: Annotated[str, Field(min_length=1, title="Service Identity")]


class MessagingCounterpartPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    account: MessagingAccountPermissionObject
    counterpart_id: Annotated[str, Field(min_length=1, title="Counterpart Id")]
    counterpart_kind: MessagingCounterpartKind
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.MESSAGING_COUNTERPART], Field(title="Kind")
    ] = PermissionObjectKind.MESSAGING_COUNTERPART


class NetworkEndpointPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    host: Annotated[str, Field(min_length=1, title="Host")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.NETWORK_ENDPOINT], Field(title="Kind")
    ] = PermissionObjectKind.NETWORK_ENDPOINT
    namespace: NetworkNamespace
    port: Annotated[int, Field(ge=1, le=65535, title="Port")]


class PlaneSaturationDetail(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    budget: RemoteProblemBudget
    limit: Annotated[int, Field(ge=1, title="Limit")]
    plane: Annotated[str, Field(min_length=1, title="Plane")]
    refusal: Annotated[
        Literal[RemoteProblemRefusal.PLANE_SATURATION], Field(title="Refusal")
    ]


class PluginRequestFacts(BaseModel):
    """
    What a person needs to read a plugin approval, set when it is created.

    The Host states these from the package it prepared, so a surface never
    reads the plugin library to word the card. ``content_digest`` is the exact
    package the approval is for; it is retained for a detail view, not a title.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    action: PluginRequestAction
    content_digest: Annotated[
        str, Field(pattern="^[0-9a-f]{64}$", title="Content Digest")
    ]
    description: Annotated[str | dict[str, str], Field(title="Description")]
    display_name: Annotated[str, Field(min_length=1, title="Display Name")]
    source: PluginRequestSource
    version: Annotated[str, Field(title="Version")]


class PublicDamagedWorkspaceDeletionView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    backup_location: Annotated[str, Field(title="Backup Location")]
    deleted_context_ids: Annotated[
        list[DeletedContextId], Field(title="Deleted Context Ids")
    ]
    phase: PublicWorkspaceDeletionPhase = PublicWorkspaceDeletionPhase.DELETED
    workspace_id: Annotated[str, Field(min_length=1, title="Workspace Id")]


class RequestValidationDetail(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    issues: Annotated[list[RequestValidationIssue], Field(title="Issues")]
    refusal: Annotated[
        Literal[RemoteProblemRefusal.REQUEST_VALIDATION], Field(title="Refusal")
    ] = RemoteProblemRefusal.REQUEST_VALIDATION


class SecretBindingPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    binding_identity: Annotated[str, Field(min_length=1, title="Binding Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.SECRET_BINDING], Field(title="Kind")
    ] = PermissionObjectKind.SECRET_BINDING
    name: Annotated[str, Field(min_length=1, title="Name")]
    owner: IMProfileOwner


class ServicePermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    endpoint_identity: Annotated[str, Field(min_length=1, title="Endpoint Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[Literal[PermissionObjectKind.SERVICE], Field(title="Kind")] = (
        PermissionObjectKind.SERVICE
    )
    owner: IMProfileOwner
    service_identity: Annotated[str, Field(min_length=1, title="Service Identity")]


class SubscriptionAction(BaseModel):
    """
    The subscription a card asks for, named by what it observes or runs.

    A file watch asks at registration. A scheduled command asks when one of
    its firings is refused, and the card's items name the refused access.
    Allow once on it covers that subscription's observations and actions
    until it is cancelled or the current goal settles.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    kind: Annotated[Literal[PermissionActionKind.SUBSCRIPTION], Field(title="Kind")] = (
        PermissionActionKind.SUBSCRIPTION
    )
    source: SubscriptionSourceKind
    subscription: Annotated[Subscription | None, Field(title="Subscription")] = None
    target: Annotated[str, Field(min_length=1, title="Target")]


class WebhookEndpointPermissionObject(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    endpoint_identity: Annotated[str, Field(min_length=1, title="Endpoint Identity")]
    instance_id: Annotated[str, Field(min_length=1, title="Instance Id")]
    kind: Annotated[
        Literal[PermissionObjectKind.WEBHOOK_ENDPOINT], Field(title="Kind")
    ] = PermissionObjectKind.WEBHOOK_ENDPOINT
    owner: IMProfileOwner


class WebhookEventValue(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    endpoint_id: Annotated[str, Field(min_length=1, title="Endpoint Id")]
    event_name: Annotated[str, Field(min_length=1, title="Event Name")]
    headers: Annotated[list[WebhookHeader], Field(title="Headers")]
    kind: Annotated[Literal[EventSourceKind.WEBHOOK], Field(title="Kind")] = (
        EventSourceKind.WEBHOOK
    )
    occurred_at: Annotated[float, Field(ge=0.0, title="Occurred At")]
    payload: Any


class AddressableChannelMessageMeta(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    name: Annotated[str, Field(title="Name")]
    origin: AddressableCommunicationOrigin | None
    reply_parent: ChannelMessageReplyParentView | None = None
    reply_summary: ChannelMessageReplySummaryView | None = None
    sender_endpoint_id: Annotated[str, Field(title="Sender Endpoint Id")]
    sender_identity: ChannelSenderIdentity
    sender_is_user: Annotated[bool, Field(title="Sender Is User")]
    sender_name: Annotated[str, Field(title="Sender Name")]


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    comment: Annotated[str, Field(title="Comment")] = ""
    decision: ApprovalDecision
    intent: Annotated[Literal[InteractionIntent.APPROVAL], Field(title="Intent")]
    rule_changes: Annotated[
        list[ApprovalRuleChange], Field(title="Rule Changes", validate_default=True)
    ] = Field(default_factory=list)
    scope: AlwaysAllowEntry | None = None
    termination: ApprovalTermination | None = None


class AuthorizationBlock(BaseModel):
    """
    The actual rule that refuses one object, and the writer who can change it.

    ``writer_context_id`` owns the rule. ``requesting_context_id`` is the
    Context asking. They are different facts. ``broader`` is true when the
    rule is an ancestor, a blanket, or a covering object rather than this
    exact target.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    broader: Annotated[bool, Field(title="Broader")]
    goal_epoch: Annotated[GoalEpoch | None, Field(title="Goal Epoch")] = None
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    object: Annotated[
        AllPermissionObjects
        | FilesystemPermissionObject
        | ContextPermissionObject
        | ChannelPermissionObject
        | MessagingAccountPermissionObject
        | MessagingCounterpartPermissionObject
        | NetworkEndpointPermissionObject
        | BrowserWorkspacePermissionObject
        | McpServerPermissionObject
        | PluginBindingPermissionObject
        | PluginCatalogPermissionObject
        | PythonEnvironmentPermissionObject
        | ExecutionEnvironmentPermissionObject
        | SecretBindingPermissionObject
        | WebhookEndpointPermissionObject
        | RuntimeResourcePermissionObject
        | ServicePermissionObject,
        Field(discriminator="kind", title="Object"),
    ]
    requesting_context_id: Annotated[
        str, Field(min_length=1, title="Requesting Context Id")
    ]
    rule_id: Annotated[str, Field(min_length=1, title="Rule Id")]
    writer_context_id: Annotated[str, Field(min_length=1, title="Writer Context Id")]
    writer_revision: Annotated[int, Field(ge=0, title="Writer Revision")]


class AuthorizationGrantChoice(BaseModel):
    """
    A future grant for one exact object the denied card asked for.

    It does not replace a NONE. The stopped operation stays stopped.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    expected_revision: Annotated[int, Field(ge=0, title="Expected Revision")]
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    object: Annotated[
        AllPermissionObjects
        | FilesystemPermissionObject
        | ContextPermissionObject
        | ChannelPermissionObject
        | MessagingAccountPermissionObject
        | MessagingCounterpartPermissionObject
        | NetworkEndpointPermissionObject
        | BrowserWorkspacePermissionObject
        | McpServerPermissionObject
        | PluginBindingPermissionObject
        | PluginCatalogPermissionObject
        | PythonEnvironmentPermissionObject
        | ExecutionEnvironmentPermissionObject
        | SecretBindingPermissionObject
        | WebhookEndpointPermissionObject
        | RuntimeResourcePermissionObject
        | ServicePermissionObject,
        Field(discriminator="kind", title="Object"),
    ]


class ChannelInteractionResponseData(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    kind: Annotated[
        Literal[ChannelMessageDataKind.INTERACTION_RESPONSE], Field(title="Kind")
    ] = ChannelMessageDataKind.INTERACTION_RESPONSE
    response: Annotated[
        ApprovalResponse
        | ConfirmationResponse
        | CollectInputResponse
        | CollectSecretResponse
        | ChooseOneResponse
        | ChooseManyResponse,
        Field(discriminator="intent", title="Response"),
    ]


class CommandAction(BaseModel):
    """
    The exact command a Shell operation froze before it asked.

    The Host states it from the prepared invocation, so a card names the
    command, its directory, who it runs as and why, and nothing re-reads
    the Agent's arguments to word it. ``script`` is the text it reads on
    standard input or the inline program an interpreter argument carries;
    ``stdin_secret`` names a secret piped on standard input instead of text.
    ``runs_any_code`` marks a program that runs whatever code it is given,
    which a person approves once or for this exact command within a task.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    argv: Annotated[list[str], Field(min_length=1, title="Argv")]
    cwd: Annotated[str, Field(min_length=1, title="Cwd")]
    justification: Annotated[str, Field(min_length=1, title="Justification")]
    kind: Annotated[Literal[PermissionActionKind.COMMAND], Field(title="Kind")] = (
        PermissionActionKind.COMMAND
    )
    operation: CommandOperation
    runs_any_code: Annotated[bool, Field(title="Runs Any Code")] = False
    runs_as: CommandRunsAs
    script: CommandScript | None = None
    stdin_secret: Annotated[StdinSecret | None, Field(title="Stdin Secret")] = None


class ContextChangedFile(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    after_hash: Annotated[str | None, Field(title="After Hash")] = None
    before_hash: Annotated[str | None, Field(title="Before Hash")] = None
    path: Annotated[str, Field(min_length=1, title="Path")]
    unified_diff: Annotated[str | None, Field(title="Unified Diff")] = None
    writes: Annotated[list[ContextFileWrite], Field(min_length=1, title="Writes")]


class ContextCompletionReport(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    active_duration_ms: Annotated[float, Field(ge=0.0, title="Active Duration Ms")]
    changed_files: Annotated[
        list[ContextChangedFile], Field(title="Changed Files", validate_default=True)
    ] = Field(default_factory=list)
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    duration_ms: Annotated[DurationMs | None, Field(title="Duration Ms")] = None
    error: ContextGoalError | None = None
    execution_error: ContextGoalError | None = None
    execution_status: ContextExecutionStatus
    interaction: ContextPendingInteraction | None = None
    output: Any | None = None
    own_step_count: Annotated[int, Field(ge=0, title="Own Step Count")]
    retry_count: Annotated[int, Field(ge=0, title="Retry Count")]
    status: ContextGoalStatus
    step_count: Annotated[int, Field(ge=0, title="Step Count")]
    summary: Annotated[str | None, Field(title="Summary")] = None
    usage: UsageMetrics


class ContextEvent(BaseModel):
    """
    One retained source-to-action rule with disposable runtime readiness.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    action: Annotated[
        MsgActionSpec | CodeActionSpec | SpawnActionView,
        Field(discriminator="kind", title="Action"),
    ]
    event_id: Annotated[str, Field(min_length=1, title="Event Id")]
    fire_count: Annotated[int, Field(ge=0, title="Fire Count")]
    last_fired_at: Annotated[float | None, Field(title="Last Fired At")] = None
    last_run: EventLastRunView | None = None
    name: Annotated[Name | None, Field(title="Name")] = None
    next_fire_at: Annotated[float | None, Field(title="Next Fire At")] = None
    origin: EventSubscriptionOrigin
    owner_context_id: Annotated[str, Field(min_length=1, title="Owner Context Id")]
    pause_reason: SpawnHoldReason | None = None
    registered_at: Annotated[float, Field(title="Registered At")]
    source: Annotated[
        TimerAtSource
        | TimerEverySource
        | TimerCronSource
        | WebhookEventSourceView
        | FileEventSource
        | WorkItemEventSource,
        Field(title="Source"),
    ]
    source_runtime: EventSourceRuntimeStatus
    status: EventSubscriptionStatus


class ContextEventListResponse(RootModel[list[ContextEvent]]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[list[ContextEvent], Field(title="ContextEventListResponse")]


class EventFiredView(BaseModel):
    """
    One fire and its effect outcome when a canonical Operation owns one.

    A message action has no Operation outcome. Its fire, input delivery and
    consumption remain separate facts from the Context's goal result.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    activity_id: Annotated[str, Field(min_length=1, title="Activity Id")]
    event_id: Annotated[str, Field(min_length=1, title="Event Id")]
    execution: Annotated[
        EventMsgExecutionView | EventCodeExecutionView | EventSpawnExecutionView,
        Field(discriminator="kind", title="Execution"),
    ]
    kind: Annotated[Literal[EventActivityKind.FIRED], Field(title="Kind")] = (
        EventActivityKind.FIRED
    )
    occurred_at: Annotated[float, Field(title="Occurred At")]
    occurrence: Annotated[
        TimerEventValue | FileEventValue | WebhookEventValue | WorkItemEventValue,
        Field(discriminator="kind", title="Occurrence"),
    ]
    outcome: OperationOutcome | None = None


class EventSourceRejectedView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    activity_id: Annotated[str, Field(min_length=1, title="Activity Id")]
    event_id: Annotated[str, Field(min_length=1, title="Event Id")]
    kind: Annotated[Literal[EventActivityKind.SOURCE_REJECTED], Field(title="Kind")] = (
        EventActivityKind.SOURCE_REJECTED
    )
    occurred_at: Annotated[float, Field(title="Occurred At")]
    occurrence: Annotated[
        TimerEventValue | FileEventValue | WebhookEventValue | WorkItemEventValue,
        Field(discriminator="kind", title="Occurrence"),
    ]
    rejection: Annotated[str, Field(title="Rejection")]


class InteractionReply(BaseModel):
    """
    One exact reply to a canonical interaction request Message.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    reply_to_message_id: Annotated[
        str, Field(min_length=1, title="Reply To Message Id")
    ]
    response: Annotated[
        ApprovalResponse
        | ConfirmationResponse
        | CollectInputResponse
        | CollectSecretResponse
        | ChooseOneResponse
        | ChooseManyResponse,
        Field(discriminator="intent", title="Response"),
    ]


class MCPServerConfig(BaseModel):
    """
    One ownerless, operator-configured MCP server.

    Package-owned declarations use :class:`McpServerDeclaration`; this model
    deliberately contains only the separate ownerless origin.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    args: Annotated[list[str], Field(title="Args")] = Field(default_factory=list)
    command: Annotated[str | None, Field(title="Command")] = None
    connect_timeout_ms: Annotated[int, Field(gt=0, title="Connect Timeout Ms")] = 30000
    cwd: Annotated[str | None, Field(title="Cwd")] = None
    description: Annotated[str, Field(title="Description")] = ""
    env: Annotated[
        dict[str, MCPTextValue | OpaqueSecretRef],
        Field(title="Env", validate_default=True),
    ] = Field(default_factory=dict)
    headers: Annotated[
        dict[str, MCPTextValue | OpaqueSecretRef],
        Field(title="Headers", validate_default=True),
    ] = Field(default_factory=dict)
    name: Annotated[str, Field(min_length=1, title="Name")]
    query_credentials: Annotated[
        dict[str, OpaqueSecretRef] | None, Field(title="Query Credentials")
    ] = None
    transport: McpTransport = McpTransport.STDIO
    url: Annotated[str | None, Field(title="Url")] = None
    userinfo: McpUrlUserinfo | None = None


class PermissionRequirement(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    level: PermissionLevel
    object: Annotated[
        AllPermissionObjects
        | FilesystemPermissionObject
        | ContextPermissionObject
        | ChannelPermissionObject
        | MessagingAccountPermissionObject
        | MessagingCounterpartPermissionObject
        | NetworkEndpointPermissionObject
        | BrowserWorkspacePermissionObject
        | McpServerPermissionObject
        | PluginBindingPermissionObject
        | PluginCatalogPermissionObject
        | PythonEnvironmentPermissionObject
        | ExecutionEnvironmentPermissionObject
        | SecretBindingPermissionObject
        | WebhookEndpointPermissionObject
        | RuntimeResourcePermissionObject
        | ServicePermissionObject,
        Field(discriminator="kind", title="Object"),
    ]


class RemoteProblem(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    code: RemoteProblemKind
    detail: Annotated[
        PlaneSaturationDetail
        | RequestValidationDetail
        | ApplicationProblemDetail
        | ApplicationProblemTextDetail
        | None,
        Field(
            description="A discriminated transport refusal or application-owned detail.",
            title="Detail",
        ),
    ] = None
    message: Annotated[str, Field(min_length=1, title="Message")]
    request_id: Annotated[str, Field(min_length=1, title="Request Id")]


class RemoteProblemEnvelope(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    detail: RemoteProblem


class AuthorizationBlockReview(BaseModel):
    """
    One explicit operator review of a recorded denial.

    ``change`` edits the blocking rule the card showed. ``grant`` records a
    future grant for one exact missing object on that same card. Neither
    answers a waiting card or resumes the stopped operation.
    """

    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    change: ApprovalRuleChange | None = None
    channel_id: Annotated[str, Field(min_length=1, title="Channel Id")]
    grant: AuthorizationGrantChoice | None = None
    request_message_id: Annotated[str, Field(min_length=1, title="Request Message Id")]


class ContextCreateSpec(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    approval: ApprovalPolicy | None = None
    folder: Annotated[Folder | None, Field(title="Folder")] = None
    initial_channel_history: Annotated[
        list[InitialChannelHistoryMessage],
        Field(title="Initial Channel History", validate_default=True),
    ] = Field(default_factory=list)
    initial_messages: Annotated[
        list[InitialUserMessage], Field(title="Initial Messages", validate_default=True)
    ] = Field(default_factory=list)
    interaction_mode: RunInteractionMode = RunInteractionMode.INTERACTIVE
    layer: AgentRole = AgentRole.WORKSPACE
    mcp_eager_activation: Annotated[bool, Field(title="Mcp Eager Activation")] = False
    mcp_servers: Annotated[list[MCPServerConfig], Field(title="Mcp Servers")]
    model_id: Annotated[str, Field(title="Model Id")]
    name: Annotated[str | None, Field(title="Name")] = None
    plugins: Annotated[list[Path], Field(title="Plugins")] = Field(default_factory=list)
    sandbox: SandboxMode | None = None
    skill_eager_activation: Annotated[
        list[str], Field(title="Skill Eager Activation")
    ] = Field(default_factory=list)
    user_timezone: Annotated[str | None, Field(title="User Timezone")] = None


class EventActivityListResponse1(RootModel[EventSourceRejectedView | EventFiredView]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[
        EventSourceRejectedView | EventFiredView, Field(discriminator="kind")
    ]


class EventActivityListResponse(RootModel[list[EventActivityListResponse1]]):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    root: Annotated[
        list[EventActivityListResponse1], Field(title="EventActivityListResponse")
    ]


class PermissionRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    action: Annotated[
        CommandAction | WebRequestAction | SubscriptionAction | None,
        Field(title="Action"),
    ] = None
    boundaries: Annotated[list[EscalationKind], Field(title="Boundaries")] = Field(
        default_factory=list
    )
    plugin: PluginRequestFacts | None = None
    reason: Annotated[str, Field(min_length=1, title="Reason")]
    requirements: Annotated[
        list[PermissionRequirement], Field(min_length=1, title="Requirements")
    ]


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    allow_always: Annotated[bool, Field(title="Allow Always")] = True
    allow_comment: Annotated[bool, Field(title="Allow Comment")] = True
    allow_task: Annotated[bool, Field(title="Allow Task")] = True
    always_allow: Annotated[
        list[AlwaysAllowEntry], Field(title="Always Allow", validate_default=True)
    ] = Field(default_factory=list)
    always_label: Annotated[str, Field(title="Always Label")] = "Always allow"
    approve_label: Annotated[str, Field(title="Approve Label")] = "Allow once"
    blocks: Annotated[
        list[AuthorizationBlock], Field(title="Blocks", validate_default=True)
    ] = Field(default_factory=list)
    comment_placeholder: Annotated[str, Field(title="Comment Placeholder")] = ""
    deny_label: Annotated[str, Field(title="Deny Label")] = "Deny"
    goal_epoch: Annotated[int, Field(ge=0, title="Goal Epoch")]
    intent: Annotated[Literal[InteractionIntent.APPROVAL], Field(title="Intent")]
    permissions: Annotated[
        list[PermissionRequest], Field(min_length=1, title="Permissions")
    ]
    scope_options: Annotated[
        list[AlwaysAllowEntry], Field(title="Scope Options", validate_default=True)
    ] = Field(default_factory=list)
    title: Annotated[Title | None, Field(title="Title")] = None
    waits_for_decision: Annotated[bool, Field(title="Waits For Decision")] = True


class ContextCreateRequest(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    args: Annotated[JsonObject, Field(validate_default=True)] = Field(
        default_factory=dict
    )
    goal: Annotated[str, Field(min_length=1, title="Goal")]
    spec: ContextCreateSpec


class AddressableChannelInteractionRequestData(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    context_id: Annotated[str, Field(min_length=1, title="Context Id")]
    kind: Annotated[
        Literal[ChannelMessageDataKind.INTERACTION_REQUEST], Field(title="Kind")
    ] = ChannelMessageDataKind.INTERACTION_REQUEST
    lifecycle: InteractionRequestLifecycleView
    request: Annotated[
        ApprovalRequest
        | ConfirmationRequest
        | CollectInputRequest
        | CollectSecretRequest
        | ChooseOneRequest
        | ChooseManyRequest,
        Field(discriminator="intent", title="Request"),
    ]


class ChannelMessageView(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    attachments: Annotated[
        list[ChannelAttachmentView], Field(title="Attachments", validate_default=True)
    ] = Field(default_factory=list)
    channel: Annotated[str, Field(min_length=1, title="Channel")]
    created_at: Annotated[float, Field(title="Created At")]
    data: Annotated[
        ChannelTextMessageData
        | ChannelMediaMessageData
        | AddressableChannelInteractionRequestData
        | ChannelInteractionResponseData,
        Field(discriminator="kind", title="Data"),
    ]
    message_id: Annotated[str, Field(min_length=1, title="Message Id")]
    meta: AddressableChannelMessageMeta


class ChannelReplyThreadPage(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        extra="forbid",
        frozen=True,
    )
    has_more: Annotated[bool, Field(title="Has More")]
    next_cursor: Annotated[NextCursor | None, Field(title="Next Cursor")]
    replies: Annotated[list[ChannelMessageView], Field(title="Replies")]
    root: ChannelMessageView


class ChannelEvent(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    cursor: Annotated[str | None, Field(title="Cursor")] = None
    data: ChannelMessageView | None = None
    kind: ChannelEventKind


class ChannelMessagePage(BaseModel):
    model_config = ConfigDict(
        defer_build=True,
        frozen=True,
    )
    has_more: Annotated[bool, Field(title="Has More")]
    messages: Annotated[
        list[ChannelMessageView], Field(title="Messages", validate_default=True)
    ] = Field(default_factory=list)
    next_cursor: Annotated[NextCursor | None, Field(title="Next Cursor")] = None
    stream_cursor: Annotated[str, Field(title="Stream Cursor")]
