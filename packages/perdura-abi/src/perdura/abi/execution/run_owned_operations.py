"""Closed Run-owned operation capability for agent-visible kernel calls."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.abi.execution.verified_route import GrantedObject
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    MessagingAccountPermissionObject,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.primitive.identities import OperationId, SecretRevision
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.abi.execution.context import StepKernelCtx
    from perdura.abi.execution.event_operations import EventRequest
    from perdura.abi.execution.handle_work import HandleWork
    from perdura.abi.execution.plugin_operations import PluginRequest
    from perdura.abi.execution.python_value import PythonValueRef
    from perdura.abi.execution.search_admission import (
        ConfiguredSearchAdmission,
        SearchAdmission,
    )
    from perdura.abi.execution.syscall import (
        OperationRecord,
    )
    from perdura.abi.execution.web_transfer_admission import (
        WebTransferGrant,
        WebTransferOperationPort,
    )
    from perdura.abi.execution.work_operations import WorkRequest
    from perdura.abi.json import JsonObject, JsonValue
    from perdura.abi.plugin.channel import (
        ChannelOperation,
        IMSessionBinding,
        SentMessageDelivery,
    )
    from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
    from perdura.abi.plugin.file_shown import FileShowDetection
    from perdura.abi.plugin.gateway import IMDiscoveredSession
    from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
    from perdura.abi.plugin.host_ports import PreparedEffectPort
    from perdura.abi.plugin.observation_shown import ObservationShownFact
    from perdura.abi.plugin.provider_search import (
        PreparedProviderSearchPort,
        WebSearchProvider,
    )
    from perdura.abi.plugin.secret_boundary import ResolvedSecretArguments
    from perdura.abi.plugin.secret_materialization import (
        SecretMaterializationRequest,
    )
    from perdura.abi.plugin.security import SecretBindingMetadata, SecretResolverPort
    from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
    from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
    from perdura.abi.tool.handle_ready import (
        HandleCompletion,
        HandleOperationSubmission,
        IMActivationDelivery,
    )


class IMSetupLifecycleSubmission(BaseModel):
    """Internal admitted lifetime for one native IM setup begin or refresh."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)


def im_setup_lifecycle_id(operation_id: OperationId) -> OperationId:
    """The Operation of the setup session that this begin or refresh opened."""

    return OperationId(f"im-setup-lifecycle:{operation_id}")


class RunOperation(StrEnum):
    CANONICAL_CODE = "run.canonical_code"


class OperationOperation(StrEnum):
    RESULT_READ = "operation.result.read"
    STATE_READ = "operation.state.read"


class WorkOperation(StrEnum):
    CREATE = "work.create"
    LIST = "work.list"
    START = "work.start"
    UPDATE = "work.update"
    COMPLETE = "work.complete"
    CANCEL = "work.cancel"
    VIEW = "work.view"


class WorkCancellationOutcome(StrEnum):
    """How a cancelled WorkItem ended, orthogonal to who cancelled it.

    The Work domain's reason vocabulary answers *who*, and one production
    reader decides a different fact from it (``work.transform._cause`` maps
    REQUESTED to OWNER_CALL and every other reason to RUNTIME). This answers
    *how it ended*, so it is a separate field: a new reason member would make
    an Agent's own call look runtime-caused and deliver the ``job.changed``
    line back to the Task that made the call.

    Declared here rather than in the kernel because the Agent-visible tool
    surface closes over it too: a plugin may not import the kernel
    (``lint-imports``' exact DAG), and transcribing the set in the tool would
    make a second authority for one knowledge point.
    """

    # The work is no longer wanted. Exactly what a cancel has always meant, so
    # it is the default rather than a compatibility value.
    ABANDONED = "abandoned"
    # The work was attempted and the goal was not met.
    FAILED = "failed"


class EventOperation(StrEnum):
    REGISTER = "event.register_subscription"
    CANCEL = "event.cancel_subscription"
    RESUME = "event.resume_subscription"
    LIST = "event.list_subscriptions"
    WEBHOOK_REGISTER = "webhook.register"
    WEBHOOK_LIST = "webhook.list"
    WEBHOOK_REMOVE = "webhook.remove"


class InteractionOperation(StrEnum):
    REQUEST_APPROVAL = "communication.request_approval"
    REQUEST_CONFIRMATION = "communication.request_confirmation"
    COLLECT_INPUT = "communication.collect_input"
    COLLECT_SECRET = ".".join(("communication", "collect_secret"))
    CHOOSE_ONE = "communication.choose_one"
    CHOOSE_MANY = "communication.choose_many"
    GET = "communication.interaction_get"
    STATE = "communication.interaction_state"


class PluginOperation(StrEnum):
    LIST = "plugin_list"
    SEARCH = "plugin_search"
    NEW = "plugin_new"
    CHECKOUT = "plugin_checkout"
    PACK = "plugin_pack"
    PREPARE_INSTALL = "plugin_prepare_install"
    INSTALL = "plugin_install"
    PREPARE_REMOTE_INSTALL = "plugin_prepare_remote_install"
    INSTALL_REMOTE = "plugin_install_remote"
    REMOVE = "plugin_remove"


class SkillOperation(StrEnum):
    LIST = "skill_list"
    ACTIVATE = "skill_activate"
    DEACTIVATE = "skill_deactivate"


class SearchOperations(Protocol):
    """The service a search of this call uses."""

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        """Authorize and freeze the actual configured keyed service without values."""
        ...

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        """Prepare the actual selected provider's private admitted search effect."""
        ...

    async def running_search_secrets(
        self, admission: SearchAdmission
    ) -> SecretResolverPort:
        """The key of this call's search, while the admitted service is still in use."""
        ...


class WebTransferOperations(Protocol):
    """The authority of this call's own transfer."""

    async def prepare(
        self,
        *,
        directory: PermissionRequirement,
        endpoint: PermissionRequirement,
        bindings: tuple[SecretBindingMetadata, ...],
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> WebTransferGrant: ...

    def operation(
        self, operation_id: OperationId, grant: WebTransferGrant
    ) -> WebTransferOperationPort: ...


class MessagingOperations(Protocol):
    """The Channels and IM sessions of this Context."""

    async def attach_im_session_for_activation(
        self,
        arguments: JsonObject,
        *,
        session: IMDiscoveredSession,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        """Attach an admitted session under the recorded IM activation call."""
        ...

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        """Whether one IM session is attached to this Task, and through what."""
        ...

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        """The provider delivery of the Message this Task posted under an identity.

        ``identity`` names one Message per Task and Channel: its MessageId is
        derived from the three, so the Message is found without reading the
        Channel's history. ``None`` means nothing was posted under it.
        """
        ...

    async def post_owned_message(
        self,
        *,
        channel_id: str,
        identity: str,
        text: str,
        account: MessagingAccountPermissionObject,
        activation_id: OperationId | None = None,
    ) -> SentMessageDelivery:
        """Post one text Message under an identity and state its delivery.

        ``identity`` names one Message per Context and Channel. The same text
        again sends nothing and answers with that Message's delivery; another
        text raises ``ValueError``.

        ``activation_id`` names the IM activation this Message greets for, so
        that an incoming message finds it.
        """
        ...

    async def post_setup_person_greeting(
        self,
        arguments: JsonObject,
        *,
        person: str,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
        activation_id: OperationId | None = None,
    ) -> IMActivationDelivery:
        """Queue one canonical send to a verified setup recipient.

        ``activation_id`` names the IM activation this Message greets for, so
        that an incoming message finds it.
        """
        ...

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        """Project authenticated setup bindings from durable Context state."""
        ...

    def setup_person_for_conversation(
        self,
        account: MessagingAccountPermissionObject,
        chat_id: str,
    ) -> str | None:
        """Prove a conversation from canonical provider acknowledgement."""
        ...

    async def accepted_channel_send_result(
        self, arguments: JsonObject
    ) -> JsonObject | None:
        """The receipt of this call's own send, None while it has posted nothing."""
        ...


class IMSetupOperations(Protocol):
    """The setup session of an IM account."""

    async def run(
        self, submission: IMSetupLifecycleSubmission, work: HandleWork
    ) -> OperationId:
        """Admit the setup session this call opened and run its work.

        It returns once the session's Operation has started. The runtime ends
        the work and records its end; a setup that made its account is ended by
        the configuration that holds the account.
        """
        ...


class ReleasedOperations(Protocol):
    """What v0.1.4 offered a third-party Plugin directly on the port.

    Built-in providers use the parts of the port instead.
    """

    async def read_web_search_service(
        self, provider: WebSearchProvider
    ) -> PreparedWebSearchService:
        """Read the actual configured singleton and its declaring-scope binding."""
        ...

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        """Authorize and freeze the actual configured keyed service without values."""
        ...

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        """Prepare the actual selected provider's private admitted search effect."""
        ...

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        """Whether one IM session is attached to this Task, and through what."""
        ...

    def im_session_of_channel(self, channel_id: str) -> str | None:
        """The endpoint of the IM session a Channel of this Task carries, if any."""
        ...

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        """The provider delivery of the Message this Task posted under an identity.

        ``identity`` names one Message per Task and Channel: its MessageId is
        derived from the three, so the Message is found without reading the
        Channel's history. ``None`` means nothing was posted under it.
        """
        ...

    async def post_owned_message(
        self,
        *,
        channel_id: str,
        identity: str,
        text: str,
        account: MessagingAccountPermissionObject,
        activation_id: OperationId | None = None,
    ) -> SentMessageDelivery:
        """Post one text Message under an identity and state its delivery.

        ``identity`` names one Message per Context and Channel. The same text
        again sends nothing and answers with that Message's delivery; another
        text raises ``ValueError``.

        ``activation_id`` names the IM activation this Message greets for, so
        that an incoming message finds it.
        """
        ...

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        """Project authenticated setup bindings from durable Context state."""
        ...

    def setup_person_for_conversation(
        self,
        account: MessagingAccountPermissionObject,
        chat_id: str,
    ) -> str | None:
        """Prove a conversation from canonical provider acknowledgement."""
        ...

    def secret_replacements(self, arguments: JsonObject) -> tuple[tuple[str, str], ...]:
        """The secrets among these arguments, each with what a text shows for it."""
        ...


class RunOwnedOperationPort(ReleasedOperations, Protocol):
    """What a provider may ask for the one recorded call it carries out."""

    @property
    def search(self) -> SearchOperations: ...

    @property
    def transfers(self) -> WebTransferOperations: ...

    @property
    def messaging(self) -> MessagingOperations: ...

    @property
    def im_setup(self) -> IMSetupOperations: ...

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        """Check the registered provider's structural condition for this native source."""
        ...

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str: ...

    def code_author(self) -> str:
        """The Agent and the CodeRun a call of code acts for, for a person to read."""
        ...

    def permission_revision(self) -> object:
        """What the Context permission decision reads, compared for equality.

        A revision that cannot be read never equals any other value.
        """
        ...

    async def read_messaging_secret_bindings(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        """Read exact selected profile metadata inside Host preparation only."""
        ...

    async def materialize_secrets(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        """Authorize actual bindings before reading values for one Host effect."""
        ...

    async def resolve_secret_inputs(
        self, tool_name: str, arguments: JsonObject
    ) -> ResolvedSecretArguments | None:
        """Fill the secret references the named tool's contract declares.

        A reference outside the declared positions refuses the call. Each
        referenced binding goes through the one secret-use permission, which an
        owned binding passes without a prompt. None when the call carries no
        declared reference, so the caller keeps its own arguments.
        """
        ...

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        """Every recorded operation of one Tool call of this Run, in order."""
        ...

    async def prepare_operation(
        self,
        operation: OperationOperation | RunOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort: ...

    async def prepare_work(
        self, operation: WorkOperation, request: WorkRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort: ...

    async def prepare_event(
        self, operation: EventOperation, request: EventRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort: ...

    async def prepare_interaction(
        self,
        operation: InteractionOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort: ...

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject: ...

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort: ...

    async def prepare_plugin(
        self, operation: PluginOperation, request: PluginRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort: ...

    async def skill(
        self, operation: SkillOperation, arguments: JsonObject
    ) -> JsonValue: ...

    def context_secret_revisions(self) -> Mapping[str, SecretRevision]:
        """The actual revision of every secret binding this Context holds, by name."""
        ...

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]: ...

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt: ...

    async def publish_file_shown(
        self, fact: FileShowDetection, content: bytes
    ) -> None: ...

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None: ...

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None: ...

    async def complete_handle_operation(self, completion: HandleCompletion) -> None: ...

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        """Record that a deferred Handle operation has begun sending."""
        ...

    async def complete_context_handle_operation(
        self, completion: HandleCompletion
    ) -> None:
        """Complete a pending Handle operation an earlier Run of this Context recorded.

        The completion is committed as the recording Run's, so its readiness
        wakes the Context the same way its own completion would.
        """
        ...

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        """Read a recorded Handle operation of the current Context across executions."""
        ...

    def handle_operation_records(self) -> tuple[OperationRecord, ...]: ...

    async def cancel_handle_work(self, operation_id: OperationId) -> bool:
        """End running work of this Context; whether any was running."""
        ...


@runtime_checkable
class RunOwnedOperationContext(Protocol):
    @property
    def run_owned_operations(self) -> RunOwnedOperationPort: ...


def require_run_owned_operations(context: object) -> RunOwnedOperationPort:
    if not isinstance(context, RunOwnedOperationContext):
        raise RuntimeError(
            "Run-owned operation provider requires a Run-owned operation port; "
            f"context_type={type(context).__qualname__!r}"
        )
    return context.run_owned_operations


__all__ = [
    "EventOperation",
    "IMSetupLifecycleSubmission",
    "IMSetupOperations",
    "InteractionOperation",
    "MessagingOperations",
    "OperationOperation",
    "PluginOperation",
    "ReleasedOperations",
    "RunOperation",
    "RunOwnedOperationContext",
    "RunOwnedOperationPort",
    "SearchOperations",
    "SkillOperation",
    "WebTransferOperations",
    "WorkCancellationOutcome",
    "WorkOperation",
    "im_setup_lifecycle_id",
    "require_run_owned_operations",
]
