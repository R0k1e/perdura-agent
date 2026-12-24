"""Context subscriptions and Instance webhook registration for an admitted Run."""

from __future__ import annotations

import ast
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

import anyio
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.event_operations import (
    EventCancelRequest,
    EventRegisterRequest,
    EventRequest,
    EventResumeRequest,
    WebhookRegisterRequest,
    WebhookRemoveRequest,
    require_event_request,
)
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    require_run_owned_operations,
)
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.notice.message import EndpointMessageSource, Message, MessageSourceKind
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventFunctionAction,
    EventSourceKind,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
    FilesystemWatchSource,
    MessageEventSource,
    RegisterEventSubscription,
    ResumeEventSubscription,
    RuntimeEventSourceSpec,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEndpointNotRegistered,
    WebhookEventSource,
    WorkItemEventSource,
    registered_subscription_id,
)
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
    SubscriptionAction,
    SubscriptionSourceKind,
    WebhookEndpointPermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretBindingMetadataReader,
    SecretLocalDecision,
    SecretNotBoundError,
)
from perdura.abi.plugin.webhook import (
    WebhookEndpointId,
    WebhookEndpointInUse,
    WebhookEndpointLimit,
    WebhookEndpointNotFound,
    WebhookNameTaken,
    WebhookNoPublicAddress,
    WebhookSecretRef,
    WebhookSecretUnresolved,
    WebhookSecretWeak,
    WebhookVerifyUnknown,
    build_webhook_ingress_url,
    canonical_webhook_endpoint_id,
    first_delivery_scheme_names,
)
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.app.context_execution_port import ContextExecutionReceipts
from perdura.app.settings_use_cases import PreparedSecretBinding, SettingsUseCases
from perdura.infra.runtime.execution.run_work_operations import (
    RunWorkOperationContext,
    _required_text,
)
from perdura.infra.runtime.file_watch_authority import (
    FileWatchAuthority,
    PreparedFileWatch,
)
from perdura.infra.transport.gateway.webhook.constants import _WEAK_SECRET_VALUES
from perdura.infra.transport.gateway.webhook.schemes import webhook_scheme_row
from perdura.kernel.context.events.commands import (
    first_event_timer_due,
    resumed_timer_due,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionNotOwned,
    EventSubscriptionRecord,
    RuntimeSubscriptionNotCancellable,
)
from perdura.kernel.context.events.registration import (
    refuse_personal_source,
    subscription_list_row,
    subscription_row,
)
from perdura.kernel.context.operation_source import caller_endpoint
from perdura.kernel.context.permissions import registration_allow_once
from perdura.kernel.context.security_commands import (
    ChangeContextSecret,
    ContextSecretChanged,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    REMOVE_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    RemoveWebhookEndpoint,
    WebhookEndpointConfig,
    WebhookEndpointRegistered,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
    derive_secret_binding_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.run.runtime_projection import submitting_request, work_flags
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    SecretBindingId,
    SecretName,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

_EVENT_SOURCE = TypeAdapter(RuntimeEventSourceSpec)


class WebhookPluginAgent(Protocol):
    async def submit_instance(self, command: Command) -> AppendReceipt: ...
    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...
    async def read_instance_message(self, message_id: MessageId) -> Message | None: ...


class WebhookSecrets(Protocol):
    def binding_metadata(self, name: str) -> SecretBindingMetadata: ...
    async def creation_binding(
        self, name: str, command_id: CommandId, intent_digest: str
    ) -> tuple[SecretBindingMetadata, SecretBindingId | None, Command | None]: ...
    def require_current(self, binding: SecretBindingMetadata) -> None: ...
    async def prepare_generated(
        self,
        binding: SecretBindingMetadata,
        expected_binding_identity: SecretBindingId | None,
        command_id: CommandId,
        replay: Command | None,
    ) -> tuple[PreparedSecretBinding, ...]: ...
    async def bind(self, prepared: tuple[PreparedSecretBinding, ...]) -> None: ...
    async def finish(self, prepared: tuple[PreparedSecretBinding, ...]) -> None: ...
    async def remove(self, binding: SecretBindingMetadata) -> None: ...


class WebhookCreationIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    endpoint_id: WebhookEndpointId
    name: str
    verify: str
    public_base_url: str
    rate_limit: int
    endpoint_limit: int
    supplied_binding: SecretBindingMetadata | None


class PreparedWebhook(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: WebhookEndpointConfig
    command: Command
    binding: SecretBindingMetadata
    expected_binding_identity: SecretBindingId | None
    secret_command_id: CommandId
    secret_replay: Command | None = None
    replay: bool = False


class PreparedWebhookRemoval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: WebhookEndpointConfig
    command: Command
    binding: SecretBindingMetadata | None


class PreparedEventOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: EventOperation
    command: Command | None = None
    subscription_id: SubscriptionId | None = None
    cancelled: bool | None = None


class RunEventOperations:
    def __init__(
        self,
        context: RunWorkOperationContext,
        *,
        webhooks: RunWebhookOperations,
        file_sources: FileWatchAuthority,
    ) -> None:
        self.context = context
        self.webhooks = webhooks
        self.file_sources = file_sources

    async def prepare(
        self, operation: EventOperation, request: EventRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        require_event_request(operation, request)
        target = ContextPermissionObject(
            instance_id=ctx.instance_id, context_id=self.context.context_id
        )
        read = PermissionRequirement(object=target, level=PermissionLevel.READ)
        native = require_run_owned_operations(ctx)
        await native.require_permissions(
            (read,),
            reason="Read the actual Context subscription targets",
            ownership=(read,),
        )
        level = (
            PermissionLevel.READ
            if operation
            in {
                EventOperation.LIST,
                EventOperation.WEBHOOK_LIST,
            }
            else PermissionLevel.READ_WRITE
        )
        requirement = PermissionRequirement(object=target, level=level)
        requirements = [requirement]
        ownership = [requirement]
        command = None
        subscription_id = None
        cancelled = None
        prepared_file: PreparedFileWatch | None = None
        if isinstance(request, EventRegisterRequest):
            source = request.source
            refuse_personal_source(self.context.snapshot().record.layer, source)
            from_code = self.context.code_claim_id is not None
            if request.action is not None and from_code:
                _require_action_code(request.action)
            elif request.action is not None:
                raise OperationRefused(
                    "A subscription action runs as a CodeRun, which a Step "
                    "cannot submit, so nothing was subscribed. Subscribe with "
                    "action=None to be woken at each firing.",
                    details={"action": request.action.name},
                )
            if from_code and isinstance(source, WorkItemEventSource):
                item = self.context.snapshot().work.get(source.work_item_id)
                if item is None or item.phase.is_terminal:
                    raise ValueError(
                        "The WorkItem event requires a live local WorkItem"
                    )
            if isinstance(source, FileEventSource):
                prepared_file = await self.file_sources.prepare(source, ctx)
                requirements.extend(prepared_file.requirements)
                ownership.extend(prepared_file.ownership)
            if isinstance(source, WebhookEventSource):
                endpoint_config = self.webhooks.require_registered(source.endpoint_id)
                endpoint_read = PermissionRequirement(
                    object=WebhookEndpointPermissionObject(
                        instance_id=ctx.instance_id,
                        owner=(
                            IMProfileOwner.instance()
                            if endpoint_config.owner_context_id is None
                            else IMProfileOwner.context(
                                endpoint_config.owner_context_id
                            )
                        ),
                        endpoint_identity=str(endpoint_config.endpoint_id),
                    ),
                    level=PermissionLevel.READ,
                )
                await native.require_permissions(
                    (endpoint_read,), reason="Read the actual webhook source endpoint"
                )
                self.webhooks.require_registered(source.endpoint_id)
                requirements.append(endpoint_read)
            elif not isinstance(
                source,
                (TimerAtSource, TimerEverySource, TimerCronSource, FileEventSource),
            ) and not (
                from_code
                and isinstance(source, WorkItemEventSource | MessageEventSource)
            ):
                raise ValueError("Unsupported prepared Event source")
            arguments = validate_json_object_projection(
                request.model_dump(mode="json"), location="Event registration request"
            )
            if prepared_file is not None:
                arguments["source"] = prepared_file.specification.model_dump(
                    mode="json"
                )
            command = self._event_command(
                operation,
                arguments,
                filesystem_source=None
                if prepared_file is None
                else prepared_file.source,
            )
            subscription_id = registered_subscription_id(str(self.context.operation_id))
        elif isinstance(request, EventCancelRequest):
            subscription_id = request.subscription_id
            owned = self._owned_subscription(subscription_id)
            if owned.subscription.origin is EventSubscriptionOrigin.RUNTIME:
                raise RuntimeSubscriptionNotCancellable(subscription_id)
            if owned.status not in {
                EventSubscriptionStatus.ACTIVE,
                EventSubscriptionStatus.PAUSED,
            }:
                cancelled = False
            else:
                command = self._event_command(
                    operation,
                    {"subscription_id": str(subscription_id)},
                    filesystem_source=None,
                )
        elif isinstance(request, EventResumeRequest):
            subscription_id = request.subscription_id
            owned = self._owned_subscription(subscription_id)
            if owned.status is not EventSubscriptionStatus.PAUSED:
                raise OperationRefused(
                    "Only a paused subscription resumes, and this one is not "
                    "paused, so nothing changed.",
                    details={
                        "subscription_id": str(subscription_id),
                        "status": owned.status.value,
                    },
                )
            command = self._event_command(
                operation,
                {"subscription_id": str(subscription_id)},
                filesystem_source=None,
            )
        elif isinstance(request, WebhookRemoveRequest):
            return self.webhooks.prepare_remove(request, ctx, requirement)
        elif isinstance(request, WebhookRegisterRequest):
            return await self.webhooks.prepare_registration(request, ctx, requirement)

        async def execute(
            command: PreparedEventOperation, execution: StepKernelCtx
        ) -> JsonValue:
            if prepared_file is not None:
                if command.subscription_id is None:
                    raise ValueError(
                        "Prepared file watch lacks its subscription identity"
                    )
                await prepared_file.publish(
                    self.context.context_id, command.subscription_id, execution
                )
            try:
                return await self.execute_prepared(command, execution)
            except BaseException:
                if (
                    prepared_file is not None
                    and command.subscription_id is not None
                    and self.context.snapshot().events.get(command.subscription_id)
                    is None
                ):
                    self.file_sources.release(
                        self.context.context_id, command.subscription_id
                    )
                raise

        return PreparedEffect(
            provider_input=PreparedEventOperation(
                operation=operation,
                command=command,
                subscription_id=subscription_id,
                cancelled=cancelled,
            ),
            _execute=execute,
            requirements=tuple(requirements),
            ownership=tuple(ownership),
            _close=None if prepared_file is None else prepared_file.close,
            refusal_aliases=()
            if prepared_file is None
            else prepared_file.refusal_aliases,
            display=_watch_display(prepared_file),
        )

    async def execute_prepared(
        self, prepared: PreparedEventOperation, ctx: StepKernelCtx
    ) -> JsonValue:
        if prepared.operation is EventOperation.LIST:
            return self._list_events()
        if prepared.operation is EventOperation.WEBHOOK_LIST:
            return self.webhooks.list()
        if prepared.subscription_id is None:
            raise ValueError("Prepared Event effect lacks its subscription identity")
        if prepared.command is not None:
            command = prepared.command
            if isinstance(command.data, RegisterEventSubscription) and isinstance(
                command.data.subscription.source, FileEventSource
            ):
                # A watch keeps the Allow once its card named it for.
                command = _holding_allow_once(command, command.data)
            await self.context.submit(command)
            if isinstance(prepared.command.data, ResumeEventSubscription):
                record = self.context.snapshot().events.require(
                    prepared.subscription_id
                )
                return {
                    "subscription_id": str(prepared.subscription_id),
                    "status": record.status.value,
                }
            if isinstance(command.data, RegisterEventSubscription):
                return subscription_row(command.data.subscription)
        result: JsonObject = {"subscription_id": str(prepared.subscription_id)}
        if prepared.cancelled is not None:
            result["cancelled"] = prepared.cancelled
        return result

    async def execute(
        self,
        operation: EventOperation,
        arguments: JsonObject,
        *,
        prepared: PreparedWebhook | None = None,
    ) -> JsonValue:
        if operation is EventOperation.LIST:
            return self._list_events()
        if operation is EventOperation.WEBHOOK_LIST:
            return self.webhooks.list()
        if operation is EventOperation.WEBHOOK_REGISTER:
            raise RuntimeError("Webhook registration executes only its prepared effect")
        if operation is EventOperation.WEBHOOK_REMOVE:
            raise RuntimeError("Webhook removal executes only its prepared effect")
        if operation is EventOperation.CANCEL:
            subscription_id = SubscriptionId(
                _required_text(arguments, "subscription_id")
            )
            owned = self._owned_subscription(subscription_id)
            if owned.subscription.origin is EventSubscriptionOrigin.RUNTIME:
                raise RuntimeSubscriptionNotCancellable(subscription_id)
            if owned.status not in {
                EventSubscriptionStatus.ACTIVE,
                EventSubscriptionStatus.PAUSED,
            }:
                return {"subscription_id": str(subscription_id), "cancelled": False}
        command = self._event_command(operation, arguments, filesystem_source=None)
        await self.context.submit(command)
        if isinstance(command.data, RegisterEventSubscription):
            subscription_id = str(command.data.subscription.subscription_id)
        elif isinstance(command.data, CancelEventSubscription):
            subscription_id = str(command.data.subscription_id)
        else:
            raise TypeError(
                "RunEventOperations.event: unexpected Command payload; "
                f"payload_type={type(command.data).__qualname__!r}"
            )
        if isinstance(command.data, RegisterEventSubscription):
            return subscription_row(command.data.subscription)
        return {"subscription_id": subscription_id}

    def _event_command(
        self,
        operation: EventOperation,
        arguments: JsonObject,
        *,
        prepared: PreparedWebhook | None = None,
        filesystem_source: FilesystemWatchSource | None,
    ) -> Command:
        command_id = self.context.command_id(operation.value)
        occurred_at = self.context.clock()
        if operation is EventOperation.REGISTER:
            subscription_id = registered_subscription_id(str(self.context.operation_id))
            source_spec = _EVENT_SOURCE.validate_python(arguments.get("source"))
            if isinstance(source_spec, WebhookEventSource):
                self.webhooks.require_registered(source_spec.endpoint_id)
            request = EventRegisterRequest.model_validate(arguments)
            if isinstance(
                source_spec,
                (TimerAtSource, TimerEverySource, TimerCronSource),
            ):
                first_event_timer_due(source_spec, occurred_at)
            is_timer = source_spec.kind is EventSourceKind.TIMER
            registered_by, goal_revision = self.context.origin_run_id, None
            state = self.context.snapshot()
            flags = work_flags(state, registered_by, None)
            claim_id = self.context.code_claim_id
            if claim_id is not None:
                submission = state.code_runs.running_submission(claim_id)
                claim = state.code_runs.running_claim(claim_id)
                if submission is None or claim is None:
                    raise PermissionError(
                        "Event registration requires a live CodeRun claim"
                    )
                registered_by = submitting_request(state, submission)
                goal_revision = claim.goal_revision
                origin = submission.inference_origin
                flags = work_flags(
                    state,
                    None if origin is None else origin.run_id,
                    submission.subscription_id,
                    inference_id=None if origin is None else origin.operation_id,
                )
            data: object = RegisterEventSubscription(
                subscription=EventSubscription(
                    subscription_id=subscription_id,
                    owner_context_id=self.context.context_id,
                    registered_by_run_id=registered_by,
                    source=source_spec,
                    filesystem_source=filesystem_source,
                    action=request.action,
                    notify=request.notify,
                    origin=EventSubscriptionOrigin.AGENT,
                    name=request.name,
                    request_flags=flags,
                ),
                event_message_id=derive_message_id(command_id, 0),
                schedule_message_id=(
                    derive_message_id(command_id, 1) if is_timer else None
                ),
                code_goal_revision=goal_revision,
                occurred_at=occurred_at,
            )
            name = REGISTER_EVENT_SUBSCRIPTION
        elif operation is EventOperation.CANCEL:
            subscription_id = SubscriptionId(
                _required_text(arguments, "subscription_id")
            )
            self._owned_subscription(subscription_id)
            data = CancelEventSubscription(
                subscription_id=subscription_id,
                event_message_id=derive_message_id(command_id, 0),
                schedule_message_id=derive_message_id(command_id, 1),
                occurred_at=occurred_at,
            )
            name = CANCEL_EVENT_SUBSCRIPTION
        elif operation is EventOperation.RESUME:
            subscription_id = SubscriptionId(
                _required_text(arguments, "subscription_id")
            )
            record = self._owned_subscription(subscription_id)
            snapshot = self.context.snapshot()
            source = record.subscription.source
            has_next = isinstance(
                source, (TimerAtSource, TimerEverySource, TimerCronSource)
            ) and (
                resumed_timer_due(
                    source,
                    record.fire_count,
                    snapshot.schedules,
                    subscription_id,
                    occurred_at,
                )
                is not None
            )
            data = ResumeEventSubscription(
                subscription_id=subscription_id,
                event_message_id=derive_message_id(command_id, 0),
                schedule_message_id=(
                    derive_message_id(command_id, 1) if has_next else None
                ),
                occurred_at=occurred_at,
            )
            name = RESUME_EVENT_SUBSCRIPTION
        else:
            raise ValueError(f"Unsupported Event operation: {operation.value!r}")
        return Command(
            command_id=command_id,
            name=name,
            data=data,
        )

    def _owned_subscription(
        self, subscription_id: SubscriptionId
    ) -> EventSubscriptionRecord:
        record = self.context.snapshot().events.get(subscription_id)
        if (
            record is None
            or record.subscription.owner_context_id != self.context.context_id
        ):
            raise EventSubscriptionNotOwned(subscription_id)
        return record

    def _list_events(self) -> list[JsonValue]:
        return [
            subscription_list_row(record)
            for record in self.context.snapshot().events.subscriptions
            if record.subscription.owner_context_id == self.context.context_id
        ]


def _holding_allow_once(command: Command, data: RegisterEventSubscription) -> Command:
    """The registration with the Allow once this call took for its watch."""

    held = registration_allow_once()
    if not held:
        return command
    return command.model_copy(
        update={
            "data": data.model_copy(
                update={
                    "subscription": data.subscription.model_copy(
                        update={"allowed_once": held}
                    )
                }
            )
        }
    )


def _require_action_code(action: EventFunctionAction) -> None:
    """Refuse an action whose code is not the definition of its async function."""

    parsed = parse_agent_code(action.code)
    if (
        parsed.error is not None
        or parsed.tree is None
        or not any(
            isinstance(node, ast.AsyncFunctionDef) and node.name == action.name
            for node in parsed.tree.body
        )
    ):
        raise ValueError(
            parsed.error
            or "An event action must be the definition of its async function"
        )


def _watch_display(prepared: PreparedFileWatch | None) -> SubscriptionAction | None:
    """A file watch's card names the watch and its folder, not one read."""

    if prepared is None or prepared.specification.directory is None:
        return None
    return SubscriptionAction(
        source=SubscriptionSourceKind.FILE,
        target=prepared.specification.directory,
    )


class RunWebhookOperations:
    """Opaque preparation precedes the guarded Context and Instance commits."""

    def __init__(
        self,
        context: RunWorkOperationContext,
        *,
        instance_state: Callable[[], InstanceRows],
        plugin_agent: WebhookPluginAgent,
        secrets: WebhookSecrets,
        public_base_url: str,
        endpoint_limit: int,
        deliveries_per_minute: int,
    ) -> None:
        self.context = context
        self.instance_state = instance_state
        self.plugin_agent = plugin_agent
        self.secrets = secrets
        self.public_base_url = public_base_url
        self.endpoint_limit = endpoint_limit
        self.deliveries_per_minute = deliveries_per_minute

    def require_owned(self, endpoint_id: WebhookEndpointId) -> WebhookEndpointConfig:
        record = self.instance_state().webhooks.endpoint(endpoint_id)
        if record is None or record.config.owner_context_id != self.context.context_id:
            raise WebhookEndpointNotFound(str(endpoint_id))
        return record.config

    def prepare_removal(self, endpoint: WebhookEndpointConfig) -> Command:
        active = self._active_subscriptions(str(endpoint.endpoint_id))
        if active:
            raise WebhookEndpointInUse(
                str(endpoint.endpoint_id), subscription_ids=active
            )
        command_id = self.context.command_id(EventOperation.WEBHOOK_REMOVE.value)
        return Command(
            command_id=command_id,
            name=REMOVE_WEBHOOK_ENDPOINT,
            data=RemoveWebhookEndpoint(
                endpoint_id=endpoint.endpoint_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=self.context.clock(),
            ),
        )

    def _registration_inputs(
        self, arguments: JsonObject, *, replay_endpoint: WebhookEndpointId | None = None
    ) -> tuple[str, str]:
        name = _required_text(arguments, "name")
        verify = str(arguments.get("verify") or "hmac")
        if webhook_scheme_row(verify) is None:
            raise WebhookVerifyUnknown(verify, schemes=first_delivery_scheme_names())
        if not self.public_base_url.strip():
            raise WebhookNoPublicAddress()
        owned = tuple(
            record
            for record in self.instance_state().webhooks.endpoints
            if record.config.owner_context_id == self.context.context_id
        )
        if replay_endpoint is None and any(
            record.config.name == name for record in owned
        ):
            raise WebhookNameTaken(name)
        if replay_endpoint is None and len(owned) >= self.endpoint_limit:
            raise WebhookEndpointLimit(limit=self.endpoint_limit)
        return name, verify

    async def prepare_registration(
        self,
        request: WebhookRegisterRequest,
        ctx: StepKernelCtx,
        context_write: PermissionRequirement,
    ) -> PreparedEffectPort:
        endpoint_id = canonical_webhook_endpoint_id(
            request.endpoint_id or f"wh-{self.context.operation_id}"
        )
        command_id = CommandId(
            derive_intent_digest(
                "webhook.creation", str(self.context.context_id), str(endpoint_id)
            )
        )
        secret_command_id = CommandId(
            derive_intent_digest(
                "webhook.credential.creation",
                str(self.context.context_id),
                str(endpoint_id),
            )
        )
        receipt = await self.plugin_agent.read_instance_command_receipt(command_id)
        original = None
        if (
            receipt is None
            and self.instance_state().webhooks.endpoint(endpoint_id) is not None
        ):
            raise PermissionError(
                "Webhook endpoint belongs to another creation proposal"
            )
        if receipt is not None:
            if len(receipt.receipt.message_ids) != 1:
                raise ValueError(
                    "Webhook creation receipt requires its exact creation fact"
                )
            original = await self.plugin_agent.read_instance_message(
                receipt.receipt.message_ids[0]
            )
            if original is None or not isinstance(
                original.data, WebhookEndpointRegistered
            ):
                raise ValueError(
                    "Webhook creation receipt has no registered endpoint fact"
                )
            if (
                original.data.config.owner_context_id != self.context.context_id
                or original.data.config.endpoint_id != endpoint_id
            ):
                raise PermissionError(
                    "Webhook creation fact belongs to another proposal"
                )
            current = self.instance_state().webhooks.endpoint(endpoint_id)
            if current is None:
                raise PermissionError(
                    "Removed webhook creation proposal cannot create another lifetime"
                )
            if current.registered_message_id != original.meta.id:
                raise PermissionError(
                    "Webhook endpoint belongs to a different creation lifetime"
                )
        name, verify = self._registration_inputs(
            {"name": request.name, "verify": request.verify},
            replay_endpoint=endpoint_id if receipt is not None else None,
        )
        generated = request.secret is None
        supplied_binding = (
            None
            if request.secret is None
            else self.secrets.binding_metadata(request.secret.name)
        )
        intent = WebhookCreationIntent(
            context_id=self.context.context_id,
            endpoint_id=endpoint_id,
            name=name,
            verify=verify,
            public_base_url=self.public_base_url.strip(),
            rate_limit=self.deliveries_per_minute,
            supplied_binding=supplied_binding,
            endpoint_limit=self.endpoint_limit,
        )
        (
            proposed_binding,
            previous_identity,
            secret_replay,
        ) = await self.secrets.creation_binding(
            f"webhook.{endpoint_id}",
            secret_command_id,
            derive_intent_digest("webhook.creation.intent", intent.model_dump_json()),
        )
        if generated:
            binding, expected = proposed_binding, previous_identity
        else:
            if supplied_binding is None:
                raise ValueError("Supplied webhook credential lacks its exact binding")
            binding, expected = supplied_binding, supplied_binding.binding_identity
        scheme = webhook_scheme_row(verify)
        if scheme is None:
            raise WebhookVerifyUnknown(verify, schemes=first_delivery_scheme_names())
        occurred_at = original.meta.at if original is not None else self.context.clock()
        config = WebhookEndpointConfig(
            endpoint_id=endpoint_id,
            provider=verify,
            public_base_url=self.public_base_url.strip(),
            auth_kind=scheme.auth_kind,
            credential_ref=WebhookSecretRef(str(binding.name)),
            credential_binding=binding,
            rate_limit=self.deliveries_per_minute,
            deliver_only=True,
            owner_context_id=self.context.context_id,
            name=name,
            registered_at=occurred_at,
            secret_generated=generated,
        )
        command = Command(
            command_id=command_id,
            name=REGISTER_WEBHOOK_ENDPOINT,
            data=RegisterWebhookEndpoint(
                config=config,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                owner_endpoint_limit=self.endpoint_limit,
            ),
        )
        if receipt is not None:
            replayed = await self.plugin_agent.submit_instance(command)
            observed = await self.plugin_agent.read_instance_command_receipt(command_id)
            if replayed != receipt.receipt or observed != receipt:
                raise ValueError(
                    "Webhook native replay did not retain its original receipt"
                )
        endpoint_write = PermissionRequirement(
            object=WebhookEndpointPermissionObject(
                instance_id=ctx.instance_id,
                owner=IMProfileOwner.context(self.context.context_id),
                endpoint_identity=str(config.endpoint_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        secret_requirement = PermissionRequirement(
            object=secret_binding_object(ctx.instance_id, binding),
            level=PermissionLevel.READ_WRITE if generated else PermissionLevel.READ,
        )
        network = network_endpoint_requirement(
            http_destination(config.public_base_url),
            instance_id=ctx.instance_id,
            namespace=NetworkNamespace.HOST,
            level=PermissionLevel.READ_WRITE,
        )
        ownership = (context_write,)
        if generated and expected is None:
            ownership += (secret_requirement,)
        elif (
            generated
            and original is not None
            and isinstance(original.data, WebhookEndpointRegistered)
            and original.data.config.secret_generated
            and original.data.config.credential_binding == binding
            and binding.owner == IMProfileOwner.context(self.context.context_id)
            and expected == binding.binding_identity
            and secret_replay is not None
            and secret_replay.command_id == secret_command_id
            and isinstance(secret_replay.data, ChangeContextSecret)
            and secret_replay.data.context_id == self.context.context_id
            and secret_replay.data.name == binding.name
            and secret_replay.data.decision is SecretLocalDecision.BIND
            and secret_replay.data.binding is not None
            and secret_replay.data.binding.binding_identity == binding.binding_identity
        ):
            # Both native creation receipts and the current binding retain this
            # exact lifetime. Its owned default still loses to current NONE.
            ownership += (secret_requirement,)
        elif not generated and binding.owner == IMProfileOwner.context(
            self.context.context_id
        ):
            ownership += (secret_requirement,)
        return PreparedEffect(
            provider_input=PreparedWebhook(
                config=config,
                command=command,
                binding=binding,
                expected_binding_identity=expected,
                secret_command_id=secret_command_id,
                secret_replay=secret_replay,
                replay=receipt is not None,
            ),
            _execute=self.register,
            requirements=(context_write, endpoint_write, network, secret_requirement),
            ownership=ownership,
        )

    async def register(
        self, prepared: PreparedWebhook, ctx: StepKernelCtx
    ) -> JsonValue:
        config = prepared.config
        if config.owner_context_id != self.context.context_id:
            raise PermissionError("Webhook registration targets another Context")
        current = self.instance_state().webhooks.endpoint(config.endpoint_id)
        if prepared.replay:
            if (
                current is None
                or not isinstance(prepared.command.data, RegisterWebhookEndpoint)
                or current.registered_message_id != prepared.command.data.message_id
            ):
                raise PermissionError(
                    "Webhook creation proposal no longer has its registered lifetime"
                )
            # This candidate has a positively known receipt; the native fingerprint
            # compares the requested intent without writing or reading a value.
            await self.plugin_agent.submit_instance(prepared.command)
            return self._view(
                config,
                subscriptions=len(self._active_subscriptions(str(config.endpoint_id))),
            )
        if current is not None:
            raise PermissionError("Webhook endpoint was registered by another creation")
        if not config.secret_generated and prepared.secret_replay is not None:
            # A prior generated creation fixes this proposal's intent too.
            # The positively known native receipt rejects changing to a supplied ref.
            await self.context.submit(prepared.secret_replay)
        backend_prepared: tuple[PreparedSecretBinding, ...] = ()
        try:
            if config.secret_generated:
                backend_prepared = await self.secrets.prepare_generated(
                    prepared.binding,
                    prepared.expected_binding_identity,
                    prepared.secret_command_id,
                    prepared.secret_replay,
                )
                await self.secrets.bind(backend_prepared)
            else:
                resolver = await require_run_owned_operations(ctx).materialize_secrets(
                    SecretMaterializationRequest(
                        bindings=(prepared.binding,), account=None
                    )
                )
                value = resolver.resolve(str(prepared.binding.name))
                if value.strip().lower() in _WEAK_SECRET_VALUES:
                    raise WebhookSecretWeak(str(prepared.binding.name))
            await self.plugin_agent.submit_instance(prepared.command)
            return self._view(config, subscriptions=0)
        finally:
            if backend_prepared:
                with anyio.CancelScope(shield=True):
                    await self.secrets.finish(backend_prepared)

    def prepare_remove(
        self,
        request: WebhookRemoveRequest,
        ctx: StepKernelCtx,
        context_write: PermissionRequirement,
    ) -> PreparedEffectPort:
        endpoint = self.require_owned(request.endpoint_id)
        command = self.prepare_removal(endpoint)
        binding = None
        requirements = [
            context_write,
            PermissionRequirement(
                object=WebhookEndpointPermissionObject(
                    instance_id=ctx.instance_id,
                    owner=IMProfileOwner.context(self.context.context_id),
                    endpoint_identity=str(endpoint.endpoint_id),
                ),
                level=PermissionLevel.READ_WRITE,
            ),
        ]
        if endpoint.secret_generated and endpoint.credential_ref is not None:
            binding = endpoint.credential_binding
            if binding is None:
                raise ValueError("Generated webhook endpoint lacks its actual binding")
            self.secrets.require_current(binding)
            requirements.append(
                PermissionRequirement(
                    object=secret_binding_object(ctx.instance_id, binding),
                    level=PermissionLevel.READ_WRITE,
                )
            )
        return PreparedEffect(
            provider_input=PreparedWebhookRemoval(
                config=endpoint, command=command, binding=binding
            ),
            _execute=self.remove,
            requirements=tuple(requirements),
            ownership=(context_write,),
        )

    def list(self) -> JsonValue:
        return [
            self._view(
                record.config,
                subscriptions=len(
                    self._active_subscriptions(str(record.config.endpoint_id))
                ),
            )
            for record in self.instance_state().webhooks.endpoints
            if record.config.owner_context_id == self.context.context_id
        ]

    def _active_subscriptions(self, endpoint_id: str) -> tuple[str, ...]:
        return tuple(
            str(record.subscription.subscription_id)
            for record in self.context.snapshot().events.subscriptions
            if record.subscription.owner_context_id == self.context.context_id
            and record.status is EventSubscriptionStatus.ACTIVE
            and isinstance(record.subscription.source, WebhookEventSource)
            and record.subscription.source.endpoint_id == endpoint_id
        )

    async def remove(
        self, prepared: PreparedWebhookRemoval, ctx: StepKernelCtx
    ) -> JsonValue:
        if self.require_owned(prepared.config.endpoint_id) != prepared.config:
            raise PermissionError("Webhook endpoint changed before removal")
        if self._active_subscriptions(str(prepared.config.endpoint_id)):
            raise WebhookEndpointInUse(
                str(prepared.config.endpoint_id),
                subscription_ids=self._active_subscriptions(
                    str(prepared.config.endpoint_id)
                ),
            )
        if prepared.binding is not None:
            self.secrets.require_current(prepared.binding)
        await self.plugin_agent.submit_instance(prepared.command)
        if prepared.binding is not None:
            await self.secrets.remove(prepared.binding)
        return control_status(ControlState.CLOSED)

    def require_registered(self, endpoint_id: str) -> WebhookEndpointConfig:
        registered = self.instance_state().webhooks.endpoint(
            WebhookEndpointId(endpoint_id)
        )
        if registered is None or registered.config.owner_context_id not in {
            None,
            self.context.context_id,
        }:
            raise WebhookEndpointNotRegistered(endpoint_id)
        return registered.config

    def _view(self, config: WebhookEndpointConfig, *, subscriptions: int) -> JsonObject:
        scheme = webhook_scheme_row(config.provider)
        sends = (
            scheme.sends.model_dump(mode="json")
            if scheme is not None
            else {
                "header": "X-Webhook-Signature",
                "value": "hex HMAC-SHA256 of the raw body",
            }
        )
        return validate_json_object_projection(
            {
                "endpoint_id": str(config.endpoint_id),
                "name": config.name,
                "url": build_webhook_ingress_url(
                    config.public_base_url, config.endpoint_id
                ),
                "verify": config.provider,
                "sends": sends,
                "secret": OpaqueSecretRef(name=str(config.credential_ref)).model_dump(
                    mode="json"
                )
                if config.credential_ref is not None
                else None,
                "secret_generated": config.secret_generated,
                "registered_at": datetime.fromtimestamp(
                    float(config.registered_at or 0), tz=UTC
                ).isoformat(),
                "subscriptions": subscriptions,
            },
            location="RunWebhookOperations.view",
        )


class ContextWebhookSecrets:
    """Webhook credentials use prepared Context revisions and the frozen Run reader."""

    def __init__(
        self,
        context: RunWorkOperationContext,
        *,
        settings: SettingsUseCases,
        bindings: SecretBindingMetadataReader,
        messages: ContextExecutionReceipts,
    ) -> None:
        self.context = context
        self.settings = settings
        self.bindings = bindings
        self.messages = messages

    def binding_metadata(self, name: str) -> SecretBindingMetadata:
        try:
            return self.bindings.binding_metadata(name)
        except SecretNotBoundError:
            raise WebhookSecretUnresolved(name) from None

    async def creation_binding(
        self, name: str, command_id: CommandId, intent_digest: str
    ) -> tuple[SecretBindingMetadata, SecretBindingId | None, Command | None]:
        identity = derive_secret_binding_id(CommandId(intent_digest), SecretName(name))
        binding = SecretBindingMetadata(
            name=SecretName(name),
            owner=IMProfileOwner.context(self.context.context_id),
            binding_identity=identity,
        )
        current = next(
            (
                item
                for item in self.context.snapshot().record.declarations.secret_bindings
                if item.name == name
            ),
            None,
        )
        receipt = await self.messages.read_command_receipt(
            self.context.context_id, command_id
        )
        replay = None
        if receipt is not None:
            if len(receipt.receipt.message_ids) != 1 or (
                stored_message_id(command_id, receipt.receipt.message_ids) is None
            ):
                raise ValueError(
                    "Webhook credential creation requires its exact native receipt"
                )
            fact = await self.messages.get_message(
                self.context.context_id, receipt.receipt.message_ids[0]
            )
            if fact is None or not isinstance(fact[2].data, ContextSecretChanged):
                raise ValueError("Webhook credential creation fact is unavailable")
            message = fact[2]
            payload = message.data
            if (
                not isinstance(payload, ContextSecretChanged)
                or payload.binding is None
                or payload.decision is not SecretLocalDecision.BIND
                or payload.context_id != self.context.context_id
                or payload.name != name
            ):
                raise PermissionError(
                    "Webhook credential creation fact targets another binding"
                )
            if (
                current is None
                or current.binding_identity != payload.binding.binding_identity
            ):
                raise PermissionError(
                    "Webhook credential proposal has spent its binding lifetime"
                )
            replay = Command(
                command_id=command_id,
                name=CommandName("context.change_secret"),
                data=ChangeContextSecret(
                    context_id=payload.context_id,
                    expected_revision=payload.expected_revision,
                    name=payload.name,
                    decision=payload.decision,
                    binding=payload.binding.model_copy(
                        update={"binding_identity": identity}
                    ),
                    message_id=message.meta.id,
                    occurred_at=message.meta.at,
                    source=message.meta.source,
                ),
            )
            replayed = await self.context.submit(replay)
            observed = await self.messages.read_command_receipt(
                self.context.context_id, command_id
            )
            if replayed != receipt.receipt or observed != receipt:
                raise ValueError(
                    "Webhook credential native replay changed its original receipt"
                )
        elif current is not None:
            raise PermissionError(
                "Webhook credential name already belongs to another creation"
            )
        return binding, None if current is None else current.binding_identity, replay

    def require_current(self, binding: SecretBindingMetadata) -> None:
        current = next(
            (
                item
                for item in self.context.snapshot().record.declarations.secret_bindings
                if item.name == binding.name
            ),
            None,
        )
        if (
            binding.owner != IMProfileOwner.context(self.context.context_id)
            or current is None
            or current.binding_identity != binding.binding_identity
        ):
            raise PermissionError("Generated webhook binding changed before its effect")

    async def prepare_generated(
        self,
        binding: SecretBindingMetadata,
        expected_binding_identity: SecretBindingId | None,
        command_id: CommandId,
        replay: Command | None,
    ) -> tuple[PreparedSecretBinding, ...]:
        if binding.owner != IMProfileOwner.context(self.context.context_id):
            raise PermissionError(
                "Generated webhook binding belongs to another Context"
            )
        current = next(
            (
                item
                for item in self.context.snapshot().record.declarations.secret_bindings
                if item.name == binding.name
            ),
            None,
        )
        actual = None if current is None else current.binding_identity
        if actual != expected_binding_identity:
            raise PermissionError(
                "Generated webhook binding changed before backend preparation"
            )
        if replay is not None:
            await self.context.submit(replay)
            if (
                not isinstance(replay.data, ChangeContextSecret)
                or replay.data.binding is None
            ):
                raise ValueError(
                    "Prepared webhook credential replay lacks its actual revision"
                )
            return (
                PreparedSecretBinding(
                    command_id=command_id,
                    name=str(binding.name),
                    revision=replay.data.binding.revision,
                    binding_identity=binding.binding_identity,
                ),
            )
        if current is not None:
            raise PermissionError("Generated webhook cannot replace a binding lifetime")
        return await self.settings.prepare_generated_context_secret(
            context_id=self.context.context_id,
            command_id=command_id,
            name=str(binding.name),
            binding_identity=binding.binding_identity,
        )

    async def bind(self, prepared: tuple[PreparedSecretBinding, ...]) -> None:
        if len(prepared) != 1:
            raise ValueError("A generated webhook requires one prepared credential")
        selected = prepared[0]
        await self._change(
            selected.name,
            SecretLocalDecision.BIND,
            InstanceSecretBinding(
                name=SecretName(selected.name),
                revision=selected.revision,
                binding_identity=selected.binding_identity,
            ),
            command_id=selected.command_id,
        )

    async def finish(self, prepared: tuple[PreparedSecretBinding, ...]) -> None:
        committed: list[PreparedSecretBinding] = []
        for item in prepared:
            fact = await self.messages.get_message(
                self.context.context_id, derive_message_id(item.command_id, 0)
            )
            if fact is None:
                continue
            payload = fact[2].data
            if (
                not isinstance(payload, ContextSecretChanged)
                or payload.context_id != self.context.context_id
                or payload.name != item.name
                or payload.decision is not SecretLocalDecision.BIND
                or payload.binding is None
                or payload.binding.revision != item.revision
                or payload.binding.binding_identity != item.binding_identity
            ):
                raise ValueError(
                    "Prepared webhook credential has a different domain fact"
                )
            committed.append(item)
        await self.settings.finalize_secret_batch(
            tuple(committed), before=None, after=self.context.snapshot().record
        )

    async def remove(self, binding: SecretBindingMetadata) -> None:
        self.require_current(binding)
        await self._change(
            str(binding.name),
            SecretLocalDecision.INHERIT,
            None,
            command_id=self.context.command_id("webhook.secret.remove"),
        )

    async def _change(
        self,
        name: str,
        decision: SecretLocalDecision,
        binding: InstanceSecretBinding | None,
        *,
        command_id: CommandId,
    ) -> None:
        state = self.context.snapshot()
        fact = await self.messages.get_message(
            self.context.context_id, derive_message_id(command_id, 0)
        )
        if fact is not None:
            payload = fact[2].data
            if (
                not isinstance(payload, ContextSecretChanged)
                or payload.context_id != self.context.context_id
                or payload.name != name
                or payload.decision != decision
                or payload.binding != binding
            ):
                raise ValueError(
                    "Webhook secret retry changed its committed declaration"
                )
            return
        await self.context.submit(
            Command(
                command_id=command_id,
                name=CommandName("context.change_secret"),
                data=ChangeContextSecret(
                    context_id=self.context.context_id,
                    expected_revision=state.record.revision,
                    name=SecretName(name),
                    decision=decision,
                    binding=binding,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.context.clock(),
                    source=EndpointMessageSource(
                        kind=MessageSourceKind.ENDPOINT,
                        endpoint_id=caller_endpoint(
                            state,
                            ContextCaller(
                                context_id=self.context.context_id,
                                run_id=self.context.origin_run_id,
                                operation_id=self.context.operation_id,
                            ),
                        ),
                    ),
                ),
            )
        )
