"""Canonical object permission rules, requests, and current-resolution contracts."""

from __future__ import annotations

from enum import Enum, StrEnum, auto
from typing import Annotated, ClassVar, Literal, Protocol

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.access_level import (
    FilesystemObjectExtent,
    PermissionLevel,
)
from perdura.abi.plugin.interaction_intent import InteractionIntent
from perdura.abi.plugin.localized_text import LocalizedText
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InstanceId,
    MessageId,
    PluginContentDigest,
    PluginVersion,
    SecretBindingId,
    SecretName,
)
from perdura.primitive.secret_identity import canonical_secret_name
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

PERMISSIONS_TOOL_MODULE = "communication.permissions"
"""The withdrawable name of the permission teaching on a user channel.

Not a registered tool module. The Host always withdraws it, so the static
definition teaches no permission or approval rule. A refusal is the only
place that guidance appears. ``request_approval`` stays callable: it asks
for a leaving and is not that teaching.
"""

PERMISSIONS_METHODS = frozenset({"request_approval"})


class PermissionDisclosure(StrEnum):
    PUBLIC = "public"
    MODEL_CONFIGURATION = "model_configuration"


class PermissionDisclosureContext(BaseModel):
    """Host-derived presentation scope; it never changes authorization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: PermissionDisclosure = PermissionDisclosure.PUBLIC
    model_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _require_actual_model_reference(self) -> PermissionDisclosureContext:
        if (self.kind is PermissionDisclosure.MODEL_CONFIGURATION) != (
            self.model_id is not None
        ):
            raise ValueError("Model disclosure requires only its actual model identity")
        return self


PUBLIC_PERMISSION_DISCLOSURE = PermissionDisclosureContext()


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
    OPAQUE_BINDING = "secret_binding"
    WEBHOOK_ENDPOINT = "webhook_endpoint"
    RUNTIME_RESOURCE = "runtime_resource"
    SERVICE = "service"


class MessagingCounterpartKind(StrEnum):
    EMAIL = "email"
    CHAT = "chat"


class NetworkNamespace(StrEnum):
    HOST = "host"
    TASK = "task"


class ExecutionEnvironmentBoundary(StrEnum):
    SANDBOX = "sandbox"
    HOST = "host"
    ELEVATED = "elevated"


class PermissionRuleLifetime(StrEnum):
    CONTINUING = "continuing"
    TASK = "task"


class PermissionRuleProvenance(StrEnum):
    OPERATOR_EDIT = "operator_edit"
    APPROVED_REQUEST = "approved_request"


class PermissionDecider(Enum):
    """Who decides whether an object may be used.

    Every member of ``PermissionObject`` states its own as ``decided_by``.
    """

    SANDBOX_MODE = auto()
    """The sandbox mode with the approval policy and always-allow."""
    RULE = auto()
    """A stored rule: one that names the object, or one for all objects."""
    NAMING_RULE = auto()
    """Only a stored rule that names the object: the Context itself runs on it."""
    PERSON = auto()
    """A person on its card each time, and a stored rule that forbids it."""
    NOBODY = auto()
    """Nobody forbids it: the Agent itself runs on it."""


class _PermissionObject(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId


class AllPermissionObjects(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.ALL] = PermissionObjectKind.ALL


class FilesystemPermissionObject(FilesystemIdentity):
    """One actual filesystem identity with an explicit containment extent."""

    decided_by: ClassVar[PermissionDecider] = PermissionDecider.SANDBOX_MODE
    kind: Literal[PermissionObjectKind.FILESYSTEM] = PermissionObjectKind.FILESYSTEM
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT

    @property
    def identity(self) -> FilesystemIdentity:
        return FilesystemIdentity(
            instance_id=self.instance_id,
            namespace=self.namespace,
            owner_context_id=self.owner_context_id,
            path=self.path,
        )


class ContextPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.NOBODY
    kind: Literal[PermissionObjectKind.CONTEXT] = PermissionObjectKind.CONTEXT
    context_id: ContextId


class ChannelPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.CHANNEL] = PermissionObjectKind.CHANNEL
    context_id: ContextId
    channel_id: ChannelId


class MessagingAccountPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.MESSAGING_ACCOUNT] = (
        PermissionObjectKind.MESSAGING_ACCOUNT
    )
    owner: IMProfileOwner
    platform: str = Field(min_length=1)
    profile_name: str = Field(min_length=1)
    account_identity: str = Field(min_length=1)
    service_identity: str = Field(min_length=1)


class MessagingCounterpartPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.MESSAGING_COUNTERPART] = (
        PermissionObjectKind.MESSAGING_COUNTERPART
    )
    account: MessagingAccountPermissionObject
    counterpart_kind: MessagingCounterpartKind
    counterpart_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def _require_account_instance(self) -> MessagingCounterpartPermissionObject:
        if self.account.instance_id != self.instance_id:
            raise ValueError(
                "Messaging counterpart and account must share their instance"
            )
        if self.counterpart_kind is MessagingCounterpartKind.EMAIL:
            if canonical_email_mailbox(self.counterpart_id) != self.counterpart_id:
                raise ValueError(
                    "Email counterpart identity requires one canonical mailbox"
                )
        return self


class NetworkEndpointPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.SANDBOX_MODE
    kind: Literal[PermissionObjectKind.NETWORK_ENDPOINT] = (
        PermissionObjectKind.NETWORK_ENDPOINT
    )
    namespace: NetworkNamespace
    # An endpoint is its host and port. Task enforcement sees connections, not
    # application protocols, so one grant covers every protocol to it.
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def canonical_host(cls, value: str) -> str:
        return NetworkDestinationRequirement(host=value, port=1).host


class BrowserWorkspacePermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.NAMING_RULE
    kind: Literal[PermissionObjectKind.BROWSER_WORKSPACE] = (
        PermissionObjectKind.BROWSER_WORKSPACE
    )
    context_id: ContextId
    profile_identity: str = Field(min_length=1)


class McpServerPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.MCP_SERVER] = PermissionObjectKind.MCP_SERVER
    owner: IMProfileOwner
    name: str = Field(min_length=1)
    endpoint_identity: str = Field(min_length=1)


class PluginBindingPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.SANDBOX_MODE
    kind: Literal[PermissionObjectKind.PLUGIN_BINDING] = (
        PermissionObjectKind.PLUGIN_BINDING
    )
    context_id: ContextId
    package_name: str = Field(min_length=1)


class PluginCatalogPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.NAMING_RULE
    kind: Literal[PermissionObjectKind.PLUGIN_CATALOG] = (
        PermissionObjectKind.PLUGIN_CATALOG
    )
    catalog_identity: str = Field(min_length=1)


class PythonEnvironmentPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.NAMING_RULE
    kind: Literal[PermissionObjectKind.PYTHON_ENVIRONMENT] = (
        PermissionObjectKind.PYTHON_ENVIRONMENT
    )
    context_id: ContextId
    environment_identity: str = Field(min_length=1)


class ExecutionEnvironmentPermissionObject(_PermissionObject):
    """Where a process runs and as whom; for one command, also that command.

    A one-shot command outside the sandbox names its exact ``argv`` and
    ``cwd``, so a grant of it is a grant of that command and not of every
    command run there. ``input_digest`` identifies what it reads on standard
    input, so a grant of one piped script is not a grant of another.
    """

    decided_by: ClassVar[PermissionDecider] = PermissionDecider.SANDBOX_MODE
    kind: Literal[PermissionObjectKind.EXECUTION_ENVIRONMENT] = (
        PermissionObjectKind.EXECUTION_ENVIRONMENT
    )
    context_id: ContextId
    boundary: ExecutionEnvironmentBoundary
    principal_identity: str = Field(min_length=1)
    argv: tuple[str, ...] = ()
    cwd: str | None = Field(default=None, min_length=1)
    input_digest: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _name_a_command_whole(self) -> ExecutionEnvironmentPermissionObject:
        if bool(self.argv) != (self.cwd is not None):
            raise ValueError("A command names both its argv and its directory")
        if self.input_digest is not None and not self.argv:
            raise ValueError("Only a named command reads a named input")
        return self


class SecretBindingPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.OPAQUE_BINDING] = (
        PermissionObjectKind.OPAQUE_BINDING
    )
    owner: IMProfileOwner
    name: SecretName
    binding_identity: SecretBindingId

    @field_validator("name")
    @classmethod
    def canonical_name(cls, value: SecretName) -> SecretName:
        return canonical_secret_name(str(value))


class WebhookEndpointPermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.NAMING_RULE
    kind: Literal[PermissionObjectKind.WEBHOOK_ENDPOINT] = (
        PermissionObjectKind.WEBHOOK_ENDPOINT
    )
    owner: IMProfileOwner
    endpoint_identity: str = Field(min_length=1)


class RuntimeResourcePermissionObject(_PermissionObject):
    kind: Literal[PermissionObjectKind.RUNTIME_RESOURCE] = (
        PermissionObjectKind.RUNTIME_RESOURCE
    )
    context_id: ContextId
    resource_kind: str = Field(min_length=1)
    resource_identity: str = Field(min_length=1)

    @property
    def decided_by(self) -> PermissionDecider:
        # A Plugin names its own running work in free text, so an unknown kind
        # is valid. The Host builds what a person answers through
        # person_answered_object, which refuses a kind that is not listed.
        if self.resource_kind in PERSON_ANSWERED_RESOURCES:
            return PermissionDecider.PERSON
        return PermissionDecider.NOBODY


# Exact objects only the person's answer on their card authorizes: never the
# sandbox mode, ownership, an always-allow entry or an all-objects grant. The
# requesting Context's card names each one by its kind and identity.
# An existing Host folder an Agent asks to open a workspace in.
WORKSPACE_FOLDER_RESOURCE = "workspace_folder"
# A workspace Personal asks to delete, by its Context id.
WORKSPACE_DELETION_RESOURCE = "workspace_deletion"
# An instance credential (stored secret) Personal asks to delete, by its name.
INSTANCE_CREDENTIAL_DELETION_RESOURCE = "instance_credential_deletion"
# An instance Plugin change Personal asks to make, by the exact change.
INSTANCE_PLUGIN_CHANGE_RESOURCE = "instance_plugin_change"
# An instance setting Personal asks to write, by its name and value.
INSTANCE_SETTING_CHANGE_RESOURCE = "instance_setting_change"
PERSON_ANSWERED_RESOURCES = frozenset(
    {
        WORKSPACE_FOLDER_RESOURCE,
        WORKSPACE_DELETION_RESOURCE,
        INSTANCE_CREDENTIAL_DELETION_RESOURCE,
        INSTANCE_PLUGIN_CHANGE_RESOURCE,
        INSTANCE_SETTING_CHANGE_RESOURCE,
    }
)


def person_answered_object(
    instance_id: InstanceId, context_id: ContextId, kind: str, identity: str
) -> RuntimeResourcePermissionObject:
    """The exact object the requesting Context's card names."""

    if kind not in PERSON_ANSWERED_RESOURCES:
        raise ValueError(f"Not a person-answered object kind: {kind}")
    return RuntimeResourcePermissionObject(
        instance_id=instance_id,
        context_id=context_id,
        resource_kind=kind,
        resource_identity=identity,
    )


def workspace_folder_object(
    instance_id: InstanceId, context_id: ContextId, folder: str
) -> RuntimeResourcePermissionObject:
    """The folder object the requesting Context's card names."""

    return person_answered_object(
        instance_id, context_id, WORKSPACE_FOLDER_RESOURCE, folder
    )


def is_person_answered_object(target: PermissionObject) -> bool:
    return target.decided_by is PermissionDecider.PERSON


class ServicePermissionObject(_PermissionObject):
    decided_by: ClassVar[PermissionDecider] = PermissionDecider.RULE
    kind: Literal[PermissionObjectKind.SERVICE] = PermissionObjectKind.SERVICE
    owner: IMProfileOwner
    service_identity: str = Field(min_length=1)
    endpoint_identity: str = Field(min_length=1)


PermissionObject = Annotated[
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
    Field(discriminator="kind"),
]


class PermissionRequirement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    object: PermissionObject
    level: PermissionLevel

    @field_validator("object")
    @classmethod
    def _require_concrete_object(cls, value: PermissionObject) -> PermissionObject:
        if isinstance(value, AllPermissionObjects):
            raise ValueError("An effect requirement must name a concrete object")
        return value

    @field_validator("level")
    @classmethod
    def _require_positive_level(cls, value: PermissionLevel) -> PermissionLevel:
        if value is PermissionLevel.NONE:
            raise ValueError("An effect requires read or read-write authority")
        return value


FilesystemRefusalAliases = tuple[
    tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]], ...
]


class PluginRequestAction(StrEnum):
    INSTALL = "install"
    ENABLE = "enable"


class PluginRequestSource(StrEnum):
    """Where the package an approval asks for comes from."""

    WORKSPACE = "workspace"
    LIBRARY = "library"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"


class PluginRequestFacts(BaseModel):
    """What a person needs to read a plugin approval, set when it is created.

    The Host states these from the package it prepared, so a surface never
    reads the plugin library to word the card. ``content_digest`` is the exact
    package the approval is for; it is retained for a detail view, not a title.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: PluginRequestAction
    display_name: str = Field(min_length=1)
    description: LocalizedText
    version: PluginVersion
    source: PluginRequestSource
    content_digest: PluginContentDigest


class PermissionActionKind(StrEnum):
    COMMAND = "command"
    WEB_REQUEST = "web_request"
    SUBSCRIPTION = "subscription"
    PAGE = "page"
    FILE = "file"


class CommandOperation(StrEnum):
    """Which one-shot Shell operation a command card asks for."""

    EXTERNAL = "external"
    SUDO = "sudo"


class CommandRunsAs(StrEnum):
    """The identity a command runs as: the person's own account, or root."""

    PERSON = "person"
    ROOT = "root"


COMMAND_SCRIPT_SHOWN_CHARACTERS = 65536
"""The most characters of a command's script a card carries; the rest is counted."""


class CommandScriptSource(StrEnum):
    """Where a command's script is: piped on standard input, or an argument."""

    STDIN = "stdin"
    ARGUMENT = "argument"


class CommandScript(BaseModel):
    """The script or input text a command runs, as its card shows it.

    ``line_count`` counts the whole text. A text longer than
    ``COMMAND_SCRIPT_SHOWN_CHARACTERS`` keeps its beginning, and
    ``omitted_characters`` says how much of the end the card leaves out.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: CommandScriptSource
    text: str = Field(min_length=1)
    line_count: int = Field(ge=1)
    omitted_characters: int = Field(default=0, ge=0)

    @classmethod
    def of(cls, source: CommandScriptSource, text: str) -> CommandScript:
        """The shown form of a whole script text."""

        shown = text[:COMMAND_SCRIPT_SHOWN_CHARACTERS]
        return cls(
            source=source,
            text=shown,
            line_count=len(text.splitlines()) or 1,
            omitted_characters=len(text) - len(shown),
        )


class CommandAction(BaseModel):
    """The exact command a Shell operation froze before it asked.

    The Host states it from the prepared invocation, so a card names the
    command, its directory, who it runs as and why, and nothing re-reads
    the Agent's arguments to word it. ``script`` is the text it reads on
    standard input or the inline program an interpreter argument carries;
    ``stdin_secret`` names a secret piped on standard input instead of text.
    ``runs_any_code`` marks a program that runs whatever code it is given,
    which a person approves once or for this exact command within a task.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PermissionActionKind.COMMAND] = PermissionActionKind.COMMAND
    operation: CommandOperation
    argv: tuple[str, ...] = Field(min_length=1)
    cwd: str = Field(min_length=1)
    runs_as: CommandRunsAs
    justification: str = Field(min_length=1)
    runs_any_code: bool = False
    script: CommandScript | None = None
    stdin_secret: SecretName | None = None

    @model_validator(mode="after")
    def _read_one_stdin(self) -> CommandAction:
        if (
            self.stdin_secret is not None
            and self.script is not None
            and self.script.source is CommandScriptSource.STDIN
        ):
            raise ValueError("A command reads either a script or a secret on stdin")
        return self


class WebRequestAction(BaseModel):
    """The method and URL of one web request, as the Agent wrote them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PermissionActionKind.WEB_REQUEST] = PermissionActionKind.WEB_REQUEST
    method: str = Field(min_length=1)
    url: str = Field(min_length=1)


class SubscriptionSourceKind(StrEnum):
    """What a subscription a card asks for observes."""

    FILE = "file"
    # A scheduled command: a timer subscription that runs a shell command.
    SCHEDULED_COMMAND = "scheduled_command"


class SubscriptionAction(BaseModel):
    """The subscription a card asks for, named by what it observes or runs.

    A file watch asks at registration. A scheduled command asks when one of
    its firings is refused, and the card's items name the refused access.
    Allow once on a file watch covers that watch's own observations until it
    is cancelled, also after a restart, and no other read. Allow once on a
    scheduled command covers that subscription's later firings until cancelled.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PermissionActionKind.SUBSCRIPTION] = PermissionActionKind.SUBSCRIPTION
    source: SubscriptionSourceKind
    # The folder a file watch observes, or the command a scheduled command runs.
    target: str = Field(min_length=1)
    # The subscription a scheduled command's card names: its label for
    # people, or its id when it has none.
    subscription: str | None = Field(default=None, min_length=1)


class PageAction(BaseModel):
    """The address a browser page goes to, as the person sees it on a card.

    Allow once on it covers that page's traffic to ``host`` until the page
    goes to another host or closes. Going to another host asks again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PermissionActionKind.PAGE] = PermissionActionKind.PAGE
    url: str = Field(min_length=1)
    host: str = Field(min_length=1)


class FileAction(BaseModel):
    """The file code opens, as the person sees it on a card.

    Allow once on it covers what code then does through that opened file,
    at the card's level, until the file is closed or the code's process ends.
    Opening the file again asks again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PermissionActionKind.FILE] = PermissionActionKind.FILE
    path: str = Field(min_length=1)


PermissionAction = Annotated[
    CommandAction | WebRequestAction | SubscriptionAction | PageAction | FileAction,
    Field(discriminator="kind"),
]

# What a provider states about its request so a card can name it.
type RequestDisplay = (
    PluginRequestFacts
    | CommandAction
    | WebRequestAction
    | SubscriptionAction
    | PageAction
    | FileAction
)


class PermissionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    requirements: tuple[PermissionRequirement, ...] = Field(min_length=1)
    reason: str = Field(min_length=1)
    # The sandbox boundaries this request asks to leave, typed, so a surface
    # words its heading from them instead of from `reason`. Empty for every
    # request that is not a sandbox leaving.
    boundaries: tuple[EscalationKind, ...] = ()
    # The plugin an install or enable request is for, so a surface names it in
    # plain words. Absent for every request that is not about one package.
    plugin: PluginRequestFacts | None = None
    # The one action this request is for, frozen by its provider: a command or
    # a web request. Absent when the requirements already name the action.
    action: PermissionAction | None = None

    @field_validator("reason")
    @classmethod
    def _require_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A permission request requires its reason")
        return normalized


class ObjectPermissionRuleDraft(BaseModel):
    """Operator intent before the owning writer assigns identity and lifetime."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str | None = Field(default=None, min_length=1)
    object: PermissionObject
    level: PermissionLevel
    lifetime: PermissionRuleLifetime


class PermissionRulesDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rules: tuple[ObjectPermissionRuleDraft, ...] = ()


class ObjectPermissionRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    object: PermissionObject
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    owner_context_id: ContextId
    goal_epoch: int | None = Field(default=None, ge=0)
    provenance: PermissionRuleProvenance
    approval_message_id: MessageId | None = None

    @model_validator(mode="after")
    def _require_lifetime_and_provenance(self) -> ObjectPermissionRule:
        if (self.lifetime is PermissionRuleLifetime.TASK) != (
            self.goal_epoch is not None
        ):
            raise ValueError(
                "Task rules require their goal epoch; continuing rules carry none"
            )
        if (
            self.level is PermissionLevel.NONE
            and self.provenance is not PermissionRuleProvenance.OPERATOR_EDIT
        ):
            raise ValueError("Only the operator may state an explicit none rule")
        if (self.provenance is PermissionRuleProvenance.APPROVED_REQUEST) != (
            self.approval_message_id is not None
        ):
            raise ValueError(
                "Approved-request provenance requires its canonical request Message"
            )
        return self


class AuthorizationBlock(BaseModel):
    """The actual rule that refuses one object, and the writer who can change it.

    ``writer_context_id`` owns the rule. ``requesting_context_id`` is the
    Context asking. They are different facts. ``broader`` is true when the
    rule is an ancestor, a blanket, or a covering object rather than this
    exact target.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str = Field(min_length=1)
    writer_context_id: ContextId
    writer_revision: int = Field(ge=0)
    object: PermissionObject
    level: PermissionLevel
    lifetime: PermissionRuleLifetime
    goal_epoch: int | None = Field(default=None, ge=0)
    broader: bool
    requesting_context_id: ContextId


class ObjectPermissionDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed: tuple[PermissionRequirement, ...] = ()
    missing: tuple[PermissionRequirement, ...] = ()
    denied: tuple[PermissionRequirement, ...] = ()
    origins: tuple[ObjectPermissionRule, ...] = ()
    blocks: tuple[AuthorizationBlock, ...] = ()
    # A changed provider proof, an ambiguous identity, or a closed lifecycle.
    # It is not a missing grant and must not become an approval card.
    structural: bool = False
    # Retained so a denial can still be told apart from a missing ask. The
    # sentence the Agent reads is ``refusal`` when it is set.
    writable_roots_only: bool = False
    refusal: str = ""
    asks: tuple[AlwaysAllowEntry, ...] = ()
    # Wider grants a person may choose instead of the exact items in ``asks``.
    scope_options: tuple[AlwaysAllowEntry, ...] = ()
    # Sandbox leavings a never policy refused. A card may show them. It does not wait.
    remediations: tuple[AlwaysAllowEntry, ...] = ()

    @property
    def permits_effect(self) -> bool:
        return not self.missing and not self.denied


PENDING_REFUSAL_STATEMENT = (
    "An approval request is pending with the user: wait for the answer, "
    "then call again."
)
FINAL_REFUSAL_STATEMENT = "This refusal stands; no approval request is pending for it."


def permission_refusal_sentence(fact: str, *, pending: bool) -> str:
    """The one sentence an Agent reads for an object permission refusal.

    Permission rules reach the Agent only here, on the refusal: the fact of
    what refused the effect, then whether an approval request is pending with
    the user or the refusal is final.
    """

    statement = PENDING_REFUSAL_STATEMENT if pending else FINAL_REFUSAL_STATEMENT
    return f"{fact} {statement}"


class PermissionConfiguration(BaseModel):
    """The one Context-owned collection of operator and approved object rules."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rules: tuple[ObjectPermissionRule, ...] = ()

    @field_validator("rules")
    @classmethod
    def _require_unique_rule_ids(
        cls, value: tuple[ObjectPermissionRule, ...]
    ) -> tuple[ObjectPermissionRule, ...]:
        if len({rule.id for rule in value}) != len(value):
            raise ValueError(
                "Permission rule identities must be unique within their owner"
            )
        return value


class PendingObjectApproval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    requirement: PermissionRequirement
    request_message_id: MessageId
    interaction_intent: Literal[InteractionIntent.APPROVAL] = InteractionIntent.APPROVAL


WRITABLE_ROOTS_ONLY_SENTENCE = (
    "Writes are allowed only in the workspace, the agentdir, the Personal "
    "directory and /tmp; no approval exists to ask for"
)

NON_INTERACTIVE_REFUSAL_SENTENCE = (
    "This run is non-interactive, so nobody can be asked for approval; "
    "authorize the required permission beforehand through workspace or "
    "instance permissions, or run interactively"
)


class PermissionDeniedError(PermissionError):
    def __init__(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        writable_roots_only: bool = False,
        refusal: str = "",
    ) -> None:
        self.requirements = requirements
        self.disclosure = disclosure
        self.writable_roots_only = writable_roots_only
        self.refusal = refusal
        super().__init__(
            refusal
            or (
                WRITABLE_ROOTS_ONLY_SENTENCE
                if writable_roots_only
                else "The sandbox refused this leaving"
            )
        )

    @property
    def agent_sentence(self) -> str:
        if self.refusal:
            return self.refusal
        return permission_refusal_sentence(
            f"{WRITABLE_ROOTS_ONLY_SENTENCE}."
            if self.writable_roots_only
            else "The sandbox refused this leaving.",
            pending=False,
        )


class PermissionCancelledError(PermissionDeniedError):
    """The operator cancelled this authorization before its effect started."""


class PermissionWaitDeferredError(PermissionCancelledError):
    """v0.1.4 deferred authorization-wait error; deferred waits are retired so nothing raises this on current hosts."""


class PermissionUnavailableReason(StrEnum):
    NON_INTERACTIVE = "non_interactive"
    SOURCE_NOT_LIVE = "source_not_live"


class PermissionUnavailableError(PermissionError):
    def __init__(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: PermissionUnavailableReason = PermissionUnavailableReason.NON_INTERACTIVE,
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
    ) -> None:
        self.requirements = requirements
        self.reason = reason
        self.disclosure = disclosure
        super().__init__(
            NON_INTERACTIVE_REFUSAL_SENTENCE
            if reason is PermissionUnavailableReason.NON_INTERACTIVE
            else "No live originating execution can request the required authority"
        )

    @property
    def agent_sentence(self) -> str:
        return permission_refusal_sentence(
            f"{NON_INTERACTIVE_REFUSAL_SENTENCE}."
            if self.reason is PermissionUnavailableReason.NON_INTERACTIVE
            else "No live originating execution can request the required permission.",
            pending=False,
        )


class PermissionRequiredError(PermissionError):
    """An effect refused immediately with retained pending approval identities."""

    def __init__(
        self,
        *,
        requirements: tuple[PermissionRequirement, ...],
        request_message_ids: tuple[MessageId, ...],
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
    ) -> None:
        if not requirements or len(requirements) != len(request_message_ids):
            raise ValueError(
                "Missing authority requires one retained request per object and level"
            )
        self.pending_approvals = tuple(
            PendingObjectApproval(
                requirement=requirement, request_message_id=message_id
            )
            for requirement, message_id in zip(
                requirements, request_message_ids, strict=True
            )
        )
        self.disclosure = disclosure
        super().__init__(
            "Required permission is pending approval; the effect did not run. request_message_ids="
            + ",".join(str(identity) for identity in self.request_message_ids)
        )

    @property
    def agent_sentence(self) -> str:
        return permission_refusal_sentence("This effect did not run.", pending=True)

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]:
        return tuple(item.requirement for item in self.pending_approvals)

    @property
    def request_message_ids(self) -> tuple[MessageId, ...]:
        return tuple(
            dict.fromkeys(item.request_message_id for item in self.pending_approvals)
        )


class LivePermissionResolver(Protocol):
    """Resolve one current Context lineage immediately before an effect."""

    async def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> ObjectPermissionDecision: ...


def module_is_withdrawn(module: str | None, *, withdrawn: frozenset[str]) -> bool:
    """Whether one tool or kernel operation module lies inside a withdrawn module.

    ``module`` is a module name and never an operation. A module belongs to a
    withdrawal when it is the withdrawn module itself or a submodule of it,
    which is how a module prefix is read everywhere a permission names one.
    """

    if module is None:
        return False
    return any(
        module == denied or module.startswith(f"{denied}.") for denied in withdrawn
    )


__all__ = [
    "FINAL_REFUSAL_STATEMENT",
    "NON_INTERACTIVE_REFUSAL_SENTENCE",
    "PENDING_REFUSAL_STATEMENT",
    "PERMISSIONS_METHODS",
    "PERMISSIONS_TOOL_MODULE",
    "PUBLIC_PERMISSION_DISCLOSURE",
    "CommandAction",
    "CommandOperation",
    "CommandRunsAs",
    "FileAction",
    "FilesystemRefusalAliases",
    "LivePermissionResolver",
    "PageAction",
    "PermissionAction",
    "PermissionActionKind",
    "PermissionConfiguration",
    "PermissionDisclosure",
    "PermissionDisclosureContext",
    # Plugins of release 0.1.4 import it here.
    "PermissionLevel",
    "PermissionRequest",
    "RequestDisplay",
    "SubscriptionAction",
    "SubscriptionSourceKind",
    "WebRequestAction",
    "module_is_withdrawn",
    "permission_refusal_sentence",
]
