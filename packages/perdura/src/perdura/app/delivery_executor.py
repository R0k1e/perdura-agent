"""Observer-driven execution of durable provider delivery obligations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

import anyio
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import CHANNEL_SEND_SECRET_INPUTS
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailConnection,
    EmailConnectionLifecyclePort,
    EmailDeliveryRoute,
    EmailOperationContext,
    EmailOperationPort,
)
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_boundary import (
    declared_secret_leaves,
    fill_secret_leaves,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    SecretResolverPort,
    contains_secret_reference,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_runtime_queries import ContextSnapshotPort
from perdura.app.im_activation_completion import (
    has_im_activation_delivery,
    im_activation_completion,
)
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.runtime_config_binding import (
    InstanceRuntimeConfigState,
)
from perdura.app.source_supervision import (
    SourceFailureRuntime,
    state_source_failure,
)
from perdura.kernel.communication.messages import (
    EmailDeliveryTarget,
    ProviderTarget,
    delivery_provider_name,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    EmailEndpointDescriptor,
    MessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.kernel.context.scheduling.models import (
    DeliveryRetryTarget,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    FIRE_RETRY,
    RECORD_OUTCOME,
    START_ATTEMPT,
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    breaker_allows_attempt,
    derive_attempt_command_id,
)
from perdura.kernel.delivery.definitions import DeliveryPolicyResolver
from perdura.kernel.delivery.models import (
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.handle_terminal_command import terminal_syscall_payload
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    ScheduleId,
)
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from pydantic import BaseModel, ConfigDict

type ProviderDeliveryResult = AcknowledgedDeliveryOutcome | FailedDeliveryOutcome

# An ATTEMPTING record found at catch-up was cut off by a process stop while
# its request may already have reached the provider.
_INTERRUPTED_ATTEMPT = DeliveryError(
    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
    detail="the process stopped while this provider attempt was in flight",
    possibly_delivered=True,
)


class DeliveryAttachmentPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    attachment: ResourceAttachment
    resource: ResourceRecord
    content: bytes


class ResolvedEmailDeliveryEnvelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    account: MessagingAccountPermissionObject
    credential_selection: SecretMaterializationRequest
    route: EmailDeliveryRoute
    subject: str
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...]
    bcc: tuple[EmailAddress, ...]
    reply_to: tuple[EmailAddress, ...]
    html: str
    in_reply_to: str
    references: tuple[str, ...]


class DeliveryProviderRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    delivery_id: DeliveryId
    message_id: MessageId
    attempt: AttemptOrdinal
    endpoint_id: EndpointId
    provider_target: ProviderTarget
    content: MessageContent
    attachments: tuple[DeliveryAttachmentPayload, ...]
    email_envelope: ResolvedEmailDeliveryEnvelope | None = None

    @property
    def native_reference(self) -> NativeDeliveryReference:
        return NativeDeliveryReference(
            context_id=self.context_id,
            delivery_id=self.delivery_id,
            message_id=self.message_id,
            attempt=self.attempt,
            endpoint_id=self.endpoint_id,
            provider_target=self.provider_target,
        )


class ProviderDeliveryPort(Protocol):
    """One provider attempt with an explicit restart idempotency capability.

    ``supports_idempotency`` means the guarantee survives process restart.
    A fresh attempt may use a provider without that guarantee, but a possibly
    delivered attempt -- cut off in flight, or orphaned as ATTEMPTING by a
    restart -- is never resent through it (``DeliveryError.may_resend``).
    Retries and durable scheduling remain outside this port.
    """

    @property
    def supports_idempotency(self) -> bool: ...

    async def send(
        self,
        request: DeliveryProviderRequest,
        *,
        idempotency_key: str,
    ) -> ProviderDeliveryResult: ...


class ProviderDeliveryPortResolver(Protocol):
    def __call__(self, target: ProviderTarget) -> ProviderDeliveryPort: ...


class DeliveryResourceReader(Protocol):
    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes: ...


class CanonicalContextResources(Protocol):
    def resolve_record(self, resource_id: ResourceId) -> ResourceRecord: ...

    def read(self, resource_id: ResourceId) -> bytes: ...


class ContextResourceRuntime(Protocol):
    def context_resource_service(
        self, context_id: ContextId
    ) -> CanonicalContextResources: ...


class ContextDeliveryResourceReader:
    """Read delivery bytes only through the canonical Job resource authority."""

    def __init__(self, runtime: ContextResourceRuntime) -> None:
        self._runtime = runtime

    async def read(self, context_id: ContextId, record: ResourceRecord) -> bytes:
        resources = self._runtime.context_resource_service(context_id)
        canonical = resources.resolve_record(record.resource_id)
        if canonical != record:
            raise RuntimeError(
                "ContextDeliveryResourceReader.read: delivery references non-canonical "
                f"resource metadata; context_id={context_id!r} "
                f"resource_id={record.resource_id!r}"
            )
        return resources.read(record.resource_id)


async def release_email_connections(
    *,
    context_id: ContextId,
    connections: EmailConnectionLifecyclePort,
    email: EmailOperationPort,
) -> None:
    """Idempotently release a closing Context's canonical Email leases."""
    for connection in connections.connections():
        if connection.execution.context_id != context_id:
            continue
        await connections.remove(
            connection.connection_id,
            operation_id=OperationId(f"email-release:{connection.connection_id}"),
        )
        await email.release(connection)


async def restore_email_connections(
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextSnapshotPort,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
    source_failures: SourceFailureRuntime,
) -> tuple[UnrestoredEmailConnection, ...]:
    """Reconcile retained Context ownership before opening any transport.

    A connection that cannot be restored is unavailable as a whole: its
    Context is told why, and it is returned for `retry_email_restores`, which
    retries it in the background.
    """

    unrestored: list[UnrestoredEmailConnection] = []
    for connection in runtime.state.gateways.email_connections:
        try:
            await _restore_email_connection(
                connection,
                runtime=runtime,
                email=email,
                configuration=configuration,
                contexts=contexts,
                connections=connections,
                prepare_lease=prepare_lease,
            )
        except Exception as error:
            reason = sanitize_diagnostic_text(str(error))
            logger.error(
                "[email-restore] connection unavailable; connection_id={} exception_type={} reason={!r}",
                connection.connection_id,
                type(error).__qualname__,
                reason,
            )
            failed = UnrestoredEmailConnection(connection, uuid4().hex)
            unrestored.append(failed)
            await _state_email_source(
                source_failures, failed, SourceHandling.UNAVAILABLE, reason
            )
    return tuple(unrestored)


async def retry_email_restores(
    unrestored: tuple[UnrestoredEmailConnection, ...],
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextSnapshotPort,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
    source_failures: SourceFailureRuntime,
) -> None:
    """Retry each unrestored connection with backoff until it is restored or gone."""

    pending = list(unrestored)
    failures = 0
    while pending:
        failures += 1
        await anyio.sleep(SOURCE_RETRY_BACKOFF.delay(failures))
        retained = runtime.state.gateways.email_connections
        still: list[UnrestoredEmailConnection] = []
        for failed in pending:
            if failed.connection not in retained:
                continue
            try:
                await _restore_email_connection(
                    failed.connection,
                    runtime=runtime,
                    email=email,
                    configuration=configuration,
                    contexts=contexts,
                    connections=connections,
                    prepare_lease=prepare_lease,
                )
            except Exception as error:
                logger.warning(
                    "[email-restore] retry failed; connection_id={} exception_type={}",
                    failed.connection.connection_id,
                    type(error).__qualname__,
                )
                still.append(failed)
                continue
            await _state_email_source(source_failures, failed, SourceHandling.RESTORED)
        pending = still


@dataclass(frozen=True)
class UnrestoredEmailConnection:
    connection: EmailConnection
    episode: str


async def _state_email_source(
    source_failures: SourceFailureRuntime,
    failed: UnrestoredEmailConnection,
    handling: SourceHandling,
    reason: str = "",
) -> None:
    connection = failed.connection
    try:
        await state_source_failure(
            source_failures,
            context_id=connection.execution.context_id,
            source=SourceIdentity(kind=SourceKind.EMAIL, name=connection.name),
            handling=handling,
            occurrence=f"{connection.connection_id}:{failed.episode}",
            reason=reason,
        )
    except Exception:
        logger.exception(
            "[email-restore] source fact not committed; connection_id={}",
            connection.connection_id,
        )


async def _restore_email_connection(
    connection: EmailConnection,
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextSnapshotPort,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
) -> None:
    if runtime.state.contexts.entry(connection.execution.context_id) is None:
        await release_email_connections(
            context_id=connection.execution.context_id,
            connections=connections,
            email=email,
        )
        return
    state = await contexts.snapshot(connection.execution.context_id)
    if state.record.lifecycle is not ContextLifecycle.OPEN:
        await release_email_connections(
            context_id=connection.execution.context_id,
            connections=connections,
            email=email,
        )
        return
    context = await configuration(
        EmailDeliveryRoute(
            owner=connection.owner,
            name=connection.name,
            execution=connection.execution,
        )
    )
    adopt = await prepare_lease(connection, context)
    restored = await email.connect(
        connection.name,
        context,
        acquisition_id=OperationId(f"email-restore:{connection.connection_id}"),
        retained=connection,
    )
    try:
        if restored.connection != connection:
            raise RuntimeError(
                "Restored adapter differs from retained canonical Email connection metadata"
            )
        adopt()
    except BaseException:
        with anyio.CancelScope(shield=True):
            await email.release(restored.connection)
        raise


class DeliveryRuntime(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def current(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None: ...


class DurableDeliveryExecutor:
    """Catch up every actionable obligation from materialized Job state."""

    def __init__(
        self,
        *,
        runtime: DeliveryRuntime,
        providers: ProviderDeliveryPortResolver,
        resources: DeliveryResourceReader,
        delivery_policies: DeliveryPolicyResolver,
        prepare_delivery: Callable[[ContextState, ProviderTarget], Awaitable[None]],
        secret_resolvers: Callable[
            [ContextState, RunId | None], Awaitable[SecretResolverPort]
        ],
    ) -> None:
        self._runtime = runtime
        self._providers = providers
        self._resources = resources
        self._delivery_policies = delivery_policies
        self._prepare_delivery = prepare_delivery
        self._secret_resolvers = secret_resolvers
        self._locks: dict[ContextId, anyio.Lock] = {}
        self._bulkheads: dict[str, tuple[int, anyio.Semaphore]] = {}

    async def catch_up(self, context_id: ContextId) -> None:
        lock = self._locks.setdefault(context_id, anyio.Lock())
        async with lock:
            while await self._advance_once(context_id):
                pass

    async def _advance_once(self, context_id: ContextId) -> bool:
        # Unsettled deliveries and Operations are current state: a Context
        # with no unsettled delivery and no IM activation awaiting its
        # greeting's delivery has nothing to catch up and loads no history.
        current = await self._runtime.current(context_id)
        if not current.delivery.unsettled() and not any(
            operation.outcome is None and has_im_activation_delivery(current, operation)
            for operation in current.current_operations.operations
        ):
            return False
        state = await self._runtime.snapshot(context_id)
        now = self._runtime.command_time()
        completion = await im_activation_completion(state, now, self._runtime)
        if completion is not None:
            await self._runtime.submit_if_operation_pending(
                context_id,
                terminal_syscall_payload(completion).operation_id,
                completion,
                deadline=self._runtime.new_deadline(),
            )
            return True
        for record in state.delivery.unsettled():
            if record.phase is DeliveryPhase.PENDING:
                await self._prepare_delivery(state, record.provider_target)
                policy = self._policy_for(record, state)
                if not breaker_allows_attempt(state.delivery, record, now, policy):
                    continue
                await self._start_initial_attempt(context_id, record, now)
                started_state = await self._runtime.snapshot(context_id)
                await self._execute_active_attempt(
                    context_id,
                    started_state,
                    started_state.delivery.require(record.delivery_id),
                    orphaned=False,
                )
                return True
            if record.phase is DeliveryPhase.ATTEMPTING:
                await self._execute_active_attempt(
                    context_id,
                    state,
                    record,
                    orphaned=True,
                )
                return True
            if record.phase is DeliveryPhase.RETRY_WAIT:
                schedule = _pending_retry_schedule(state, record.delivery_id)
                if schedule is None or schedule.due_at > now:
                    continue
                await self._prepare_delivery(state, record.provider_target)
                policy = self._policy_for(record, state)
                if not breaker_allows_attempt(state.delivery, record, now, policy):
                    continue
                await self._fire_retry(context_id, record, schedule, now)
                started_state = await self._runtime.snapshot(context_id)
                await self._execute_active_attempt(
                    context_id,
                    started_state,
                    started_state.delivery.require(record.delivery_id),
                    orphaned=False,
                )
                return True
        return False

    async def _start_initial_attempt(
        self,
        context_id: ContextId,
        record: DeliveryRecord,
        occurred_at: OccurredAt,
    ) -> None:
        attempt = AttemptOrdinal(1)
        command_id = derive_attempt_command_id(record.delivery_id, attempt)
        await self._runtime.submit(
            context_id,
            Command(
                command_id=command_id,
                name=START_ATTEMPT,
                data=StartDeliveryAttempt(
                    delivery_id=record.delivery_id,
                    attempt=attempt,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )

    async def _fire_retry(
        self,
        context_id: ContextId,
        record: DeliveryRecord,
        schedule: ScheduleRecord,
        occurred_at: OccurredAt,
    ) -> None:
        if not isinstance(schedule.target, DeliveryRetryTarget):
            raise ValueError("delivery retry schedule requires DeliveryRetryTarget")
        command_id = derive_attempt_command_id(
            record.delivery_id, schedule.target.next_attempt
        )
        await self._runtime.submit(
            context_id,
            Command(
                command_id=command_id,
                name=FIRE_RETRY,
                data=FireDeliveryRetry(
                    delivery_id=record.delivery_id,
                    attempt=schedule.target.next_attempt,
                    schedule_id=schedule.schedule_id,
                    fired_at=occurred_at,
                    schedule_fired_message_id=derive_message_id(command_id, 0),
                    attempted_message_id=derive_message_id(command_id, 1),
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )

    async def _delivery_attachments(
        self,
        context_id: ContextId,
        state: ContextState,
        posted: PostedCommunicationMessage,
    ) -> tuple[DeliveryAttachmentPayload, ...]:
        return tuple(
            [
                DeliveryAttachmentPayload(
                    attachment=attachment,
                    resource=resource,
                    content=await self._resources.read(context_id, resource),
                )
                for attachment in posted.attachments
                for resource in (state.resources.require(attachment.resource_id),)
            ]
        )

    async def _execute_active_attempt(
        self,
        context_id: ContextId,
        state: ContextState,
        record: DeliveryRecord,
        *,
        orphaned: bool,
    ) -> None:
        attempt = record.active_attempt
        if attempt is None:
            raise ValueError("attempting delivery requires active_attempt")
        posted = state.communication.posted_message(record.message_id)
        provider_name = delivery_provider_name(record.provider_target)
        await self._prepare_delivery(state, record.provider_target)
        provider = self._providers(record.provider_target)
        delivery_policy = self._delivery_policies(
            provider_name, state=state, target=record.provider_target
        )
        port_supports_idempotency = provider.supports_idempotency
        if orphaned and not _INTERRUPTED_ATTEMPT.may_resend(
            port_supports_idempotency=port_supports_idempotency
        ):
            outcome: ProviderDeliveryResult = FailedDeliveryOutcome(
                error=_INTERRUPTED_ATTEMPT
            )
        else:
            try:
                attachments = await self._delivery_attachments(
                    context_id, state, posted
                )
            except (LookupError, OSError, ResourceNotRegistered) as error:
                outcome = FailedDeliveryOutcome(
                    error=DeliveryError(
                        category=DeliveryErrorCategory.VALIDATION,
                        detail=f"Delivery file could not be read: {error}",
                        possibly_delivered=False,
                    )
                )
            else:
                request = DeliveryProviderRequest(
                    context_id=context_id,
                    delivery_id=record.delivery_id,
                    message_id=record.message_id,
                    attempt=attempt,
                    endpoint_id=record.endpoint_id,
                    provider_target=record.provider_target,
                    content=await _filled_delivery_content(
                        posted,
                        state=state,
                        context_id=context_id,
                        secret_resolvers=self._secret_resolvers,
                    ),
                    attachments=attachments,
                    email_envelope=_resolve_email_envelope(
                        state, record.provider_target
                    ),
                )
                try:
                    async with self._bulkhead(provider_name, delivery_policy):
                        with anyio.fail_after(delivery_policy.timeout_seconds):
                            outcome = await provider.send(
                                request,
                                idempotency_key=f"{record.delivery_id}:{attempt}",
                            )
                except TimeoutError:
                    outcome = FailedDeliveryOutcome(
                        error=DeliveryError(
                            category=DeliveryErrorCategory.TIMEOUT,
                            detail=(
                                "provider delivery attempt timed out; "
                                f"provider={provider_name!r} "
                                f"timeout_seconds={delivery_policy.timeout_seconds!r}"
                            ),
                            possibly_delivered=True,
                        )
                    )
        occurred_at = self._runtime.command_time()
        command_id = _outcome_command_id(record.delivery_id, attempt)
        companion_message_id = (
            None
            if isinstance(outcome, AcknowledgedDeliveryOutcome)
            else derive_message_id(command_id, 1)
        )
        retry_schedule_id = _retry_schedule_id(
            record,
            attempt,
            outcome,
            delivery_policy,
            port_supports_idempotency=port_supports_idempotency,
        )
        await self._runtime.submit(
            context_id,
            Command(
                command_id=command_id,
                name=RECORD_OUTCOME,
                data=RecordDeliveryOutcome(
                    delivery_id=record.delivery_id,
                    attempt=attempt,
                    outcome=outcome,
                    port_supports_idempotency=port_supports_idempotency,
                    outcome_message_id=derive_message_id(command_id, 0),
                    companion_message_id=companion_message_id,
                    retry_schedule_id=retry_schedule_id,
                    occurred_at=occurred_at,
                ),
            ),
            deadline=self._runtime.new_deadline(),
        )

    def _policy_for(
        self, record: DeliveryRecord, state: ContextState
    ) -> DeliveryPolicy:
        return self._delivery_policies(
            delivery_provider_name(record.provider_target),
            state=state,
            target=record.provider_target,
        )

    def _bulkhead(
        self,
        provider: str,
        policy: DeliveryPolicy,
    ) -> anyio.Semaphore:
        existing = self._bulkheads.get(provider)
        if existing is None:
            semaphore = anyio.Semaphore(policy.bulkhead_max_concurrency)
            self._bulkheads[provider] = (
                policy.bulkhead_max_concurrency,
                semaphore,
            )
            return semaphore
        configured_limit, semaphore = existing
        if configured_limit != policy.bulkhead_max_concurrency:
            raise ValueError(
                "DurableDeliveryExecutor: provider bulkhead policy changed during "
                "runtime; "
                f"provider={provider!r} configured_limit={configured_limit!r} "
                f"requested_limit={policy.bulkhead_max_concurrency!r}"
            )
        return semaphore


def _pending_retry_schedule(
    state: ContextState,
    delivery_id: DeliveryId,
) -> ScheduleRecord | None:
    matches = tuple(
        schedule
        for schedule in state.schedules.pending()
        if schedule.purpose is SchedulePurpose.DELIVERY_RETRY
        and isinstance(schedule.target, DeliveryRetryTarget)
        and schedule.target.delivery_id == delivery_id
    )
    if len(matches) > 1:
        raise ValueError(
            "delivery catch-up found multiple pending retry schedules; "
            f"delivery_id={delivery_id!r} count={len(matches)}"
        )
    return matches[0] if matches else None


def _outcome_command_id(
    delivery_id: DeliveryId,
    attempt: AttemptOrdinal,
) -> CommandId:
    return CommandId(
        derive_intent_digest("delivery-outcome", str(delivery_id), str(attempt))
    )


async def _filled_delivery_content(
    posted: PostedCommunicationMessage,
    *,
    state: ContextState,
    context_id: ContextId,
    secret_resolvers: Callable[
        [ContextState, RunId | None], Awaitable[SecretResolverPort]
    ],
) -> MessageContent:
    content = posted.content
    if not isinstance(content, TextMessageContent):
        return content
    if not contains_secret_reference(content.text):
        return content
    origin = posted.origin
    if origin is None:
        sender = state.communication.endpoint(
            posted.sender_endpoint_id
        ).endpoint.descriptor
        if (
            not isinstance(sender, ContextEndpointDescriptor)
            or sender.context_id != context_id
        ):
            raise RuntimeError(
                "Secret delivery requires its actual owning Context source"
            )
        run_id = None
    else:
        if origin.context_id != context_id:
            raise RuntimeError("Secret delivery cannot substitute its source Context")
        converted = state.code_runs.record(CodeRunId(str(origin.step_id)))
        if converted is not None:
            # The upgrade made the released Step a CodeRun of its Context;
            # the Context's own secrets fill what it sent.
            if converted.run_id != origin.run_id:
                raise RuntimeError(
                    "Secret delivery provenance does not belong to its canonical Run"
                )
            run_id = None
        else:
            run = run_by_id(state, origin.run_id)
            step = legacy_steps.step_by_id(state, origin.step_id)
            if step.run_id != run.invocation.run_id or step.context_id != context_id:
                raise RuntimeError(
                    "Secret delivery provenance does not belong to its canonical Run"
                )
            run_id = origin.run_id
    resolver = await secret_resolvers(state, run_id)
    sent: JsonObject = {"text": content.text}
    filled = fill_secret_leaves(
        sent, declared_secret_leaves(sent, CHANNEL_SEND_SECRET_INPUTS), resolver
    ).arguments["text"]
    if not isinstance(filled, str) or not filled:
        raise TypeError(
            f"im.send.text must fill to text; got {type(filled).__qualname__!r}"
        )
    return content.model_copy(update={"text": filled})


def _resolve_email_envelope(
    state: ContextState,
    target: ProviderTarget,
) -> ResolvedEmailDeliveryEnvelope | None:
    if not isinstance(target, EmailDeliveryTarget):
        return None

    def addresses(endpoint_ids: tuple[EndpointId, ...]) -> tuple[EmailAddress, ...]:
        resolved: list[EmailAddress] = []
        for endpoint_id in endpoint_ids:
            descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
            if not isinstance(descriptor, EmailEndpointDescriptor):
                raise ValueError(
                    "DurableDeliveryExecutor: Email target requires Email endpoint; "
                    f"endpoint_id={endpoint_id!r} descriptor={descriptor!r}"
                )
            resolved.append(EmailAddress(address=descriptor.mailbox_address))
        return tuple(resolved)

    return ResolvedEmailDeliveryEnvelope(
        account=target.account,
        credential_selection=target.credential_selection,
        route=target.route,
        subject=target.subject,
        to=addresses(target.to_endpoint_ids),
        cc=addresses(target.cc_endpoint_ids),
        bcc=addresses(target.bcc_endpoint_ids),
        reply_to=addresses(target.reply_to_endpoint_ids),
        html=target.html,
        in_reply_to=target.in_reply_to,
        references=target.references,
    )


def _retry_schedule_id(
    record: DeliveryRecord,
    attempt: AttemptOrdinal,
    outcome: ProviderDeliveryResult,
    policy: DeliveryPolicy,
    *,
    port_supports_idempotency: bool,
) -> ScheduleId | None:
    if isinstance(outcome, AcknowledgedDeliveryOutcome):
        return None
    if (
        not outcome.error.may_resend(
            port_supports_idempotency=port_supports_idempotency
        )
        or policy.retry_delay_after(attempt) is None
    ):
        return None
    return ScheduleId(
        derive_intent_digest(
            "delivery-retry-schedule",
            str(record.delivery_id),
            str(attempt + 1),
        )
    )


__all__ = [
    "DeliveryAttachmentPayload",
    "DeliveryPolicyResolver",
    "DeliveryProviderRequest",
    "DeliveryResourceReader",
    "DeliveryRuntime",
    "DurableDeliveryExecutor",
    "ProviderDeliveryPort",
    "ProviderDeliveryPortResolver",
    "ProviderDeliveryResult",
    "ResolvedEmailDeliveryEnvelope",
]
