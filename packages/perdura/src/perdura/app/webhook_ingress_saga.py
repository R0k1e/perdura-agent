"""Recoverable ingress effects derived from committed webhook Messages."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    RecordExternalEventFire,
)
from perdura.abi.plugin.gateway import (
    CommittedIMIngressIntent,
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMEvent,
    InboundEventRefusalKind,
    InboundEventRefused,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.context_actor_access import (
    ContextOwnerFailure,
    ContextRuntimeUnavailableError,
)
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressRuntime,
    CommunicationIngressService,
    ingress_rejection_reason,
)
from perdura.app.im_ingress_envelope import AnswerNotTaken
from perdura.app.inbound_workspace_delivery import InboundWorkspaces
from perdura.app.refused_inputs import RefusedInputKind, RefusedInputs
from perdura.kernel.context.events.models import WebhookEventValue
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.webhook_delivery_state import (
    WebhookTargetId,
    WebhookTargetOutcome,
    WebhookTargetOutcomeStatus,
)
from perdura.kernel.instance.webhooks import (
    RECORD_WEBHOOK_TARGET_OUTCOME,
    WEBHOOK_DELIVERY_RECEIVED,
    RecordWebhookTargetOutcome,
    WebhookDeliveryReceived,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import CommandId
from pydantic import BaseModel, ConfigDict


class WebhookIngressFailureKind(StrEnum):
    ENDPOINT_UNBOUND = "endpoint_unbound"
    ENDPOINT_AMBIGUOUS = "endpoint_ambiguous"
    TARGET_EFFECT_FAILED = "target_effect_failed"
    INGRESS_POLICY_REJECTED = "ingress_policy_rejected"
    INGRESS_REFUSED = "ingress_refused"
    IM_SOURCE_UNVERIFIED = "im_source_unverified"


class WebhookIngressFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: WebhookIngressFailureKind
    endpoint_id: str
    caused_by: str
    match_count: int
    target_id: str = ""
    error_type: str = ""
    error_message: str = ""


class WebhookIngressSagaResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    submitted_effect_count: int = 0
    failures: tuple[WebhookIngressFailure, ...] = ()


class WebhookIngressSagaRuntime(CommunicationIngressRuntime, Protocol):
    pass


class CommittedIMIngressEnricher(Protocol):
    async def __call__(self, profile: GatewayProfile, event: IMEvent) -> IMEvent: ...


class UntakenAnswers(Protocol):
    def __call__(
        self, profile: GatewayProfile, chat_id: str, refusal: AnswerNotTaken
    ) -> None:
        """Start telling the person in the chat; it holds up no delivery."""
        ...


@runtime_checkable
class CommittedWebhookIngressPlanner(Protocol):
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed: Message,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        """Parse committed provider data only.

        ``agent_identity`` is the Agent's own account on this provider, read by
        the caller from the committed gateway profile. A planner may not look it
        up: replaying a committed delivery must produce the same events it
        produced the first time, and a live lookup would make that depend on the
        network.
        """
        ...


class CommittedWebhookIngressSaga:
    """Execute idempotent effects from one already-committed Instance Message."""

    def __init__(
        self,
        planner: CommittedWebhookIngressPlanner,
        *,
        approval_grants: HostApprovalGrants,
        enrich: CommittedIMIngressEnricher,
        workspaces: InboundWorkspaces | None = None,
        refused_inputs: RefusedInputs | None = None,
        always_allow: AlwaysAllowSettings | None = None,
        tell_untaken: UntakenAnswers | None = None,
    ) -> None:
        self._always_allow = always_allow
        self._tell_untaken = tell_untaken
        self._refused_inputs = refused_inputs
        self._approval_grants = approval_grants
        self._planner = planner
        self._enrich = enrich
        self._workspaces = workspaces

    async def execute(
        self,
        runtime: WebhookIngressSagaRuntime,
        committed: Message,
    ) -> WebhookIngressSagaResult:
        if committed.meta.name != WEBHOOK_DELIVERY_RECEIVED:
            raise ValueError(
                "CommittedWebhookIngressSaga.execute: expected "
                "webhook.delivery_received"
            )
        delivery = revalidate_closed_frozen_model(
            committed.data,
            model_type=WebhookDeliveryReceived,
            location="CommittedWebhookIngressSaga.execute",
        )
        endpoint_record = runtime.state.webhooks.endpoint(delivery.endpoint_id)
        if endpoint_record is None:
            return WebhookIngressSagaResult(
                submitted_effect_count=0,
                failures=(),
            )
        if endpoint_record.config.profile_id is not None and delivery.im_source is None:
            return WebhookIngressSagaResult(
                failures=(
                    WebhookIngressFailure(
                        kind=WebhookIngressFailureKind.IM_SOURCE_UNVERIFIED,
                        endpoint_id=str(delivery.endpoint_id),
                        caused_by=str(committed.meta.id),
                        match_count=0,
                    ),
                )
            )
        submitted = 0
        failures: list[WebhookIngressFailure] = []
        delivery_record = next(
            (
                record
                for record in runtime.state.webhooks.deliveries
                if record.received_message_id == committed.meta.id
            ),
            None,
        )
        terminal_targets = (
            frozenset(outcome.target_id for outcome in delivery_record.target_outcomes)
            if delivery_record is not None
            else frozenset()
        )
        fireable_payload = (
            delivery.payload if isinstance(delivery.payload, dict) else None
        )
        for target in endpoint_record.config.targets:
            if fireable_payload is None:
                break
            target_id = _target_id(target.context_id, target.subscription_id)
            if target_id in terminal_targets:
                continue
            command_id = _effect_command_id(
                committed,
                "event",
                str(target.context_id),
                str(target.subscription_id),
            )
            try:
                await runtime.submit(
                    target.context_id,
                    Command(
                        command_id=command_id,
                        name=RECORD_EXTERNAL_EVENT_FIRE,
                        data=RecordExternalEventFire(
                            subscription_id=target.subscription_id,
                            source=WebhookEventValue(
                                endpoint_id=str(delivery.endpoint_id),
                                event_name=delivery.event_name,
                                headers=delivery.headers,
                                payload=fireable_payload,
                                occurred_at=committed.meta.at,
                            ),
                            instance_delivery_message_id=committed.meta.id,
                            event_message_id=derive_message_id(command_id, 0),
                            occurred_at=committed.meta.at,
                        ),
                    ),
                    deadline=runtime.new_deadline(),
                )
            except Exception as error:
                if (
                    self._refused_inputs is not None
                    and isinstance(error, ContextRuntimeUnavailableError)
                    and error.failure is ContextOwnerFailure.RECORDS_INVALID
                ):
                    self._refused_inputs.refused(
                        target.context_id,
                        RefusedInputKind.WEBHOOK,
                        "A delivery of the webhook "
                        f"{endpoint_record.config.name or str(delivery.endpoint_id)} "
                        "was not taken.",
                        error,
                    )
                await _record_target_outcome(
                    runtime,
                    committed,
                    WebhookTargetOutcome(
                        target_id=target_id,
                        status=WebhookTargetOutcomeStatus.FAILED,
                        attempt=1,
                        error_type=type(error).__qualname__,
                        error_message="Downstream webhook target submission failed.",
                    ),
                )
                failures.append(
                    WebhookIngressFailure(
                        kind=WebhookIngressFailureKind.TARGET_EFFECT_FAILED,
                        endpoint_id=str(delivery.endpoint_id),
                        caused_by=str(committed.meta.id),
                        match_count=0,
                        target_id=str(target_id),
                        error_type=type(error).__qualname__,
                        error_message="Downstream webhook target submission failed.",
                    )
                )
                continue
            await _record_target_outcome(
                runtime,
                committed,
                WebhookTargetOutcome(
                    target_id=target_id,
                    status=WebhookTargetOutcomeStatus.SUCCEEDED,
                    attempt=1,
                ),
            )
            submitted += 1
        if endpoint_record.config.deliver_only:
            return WebhookIngressSagaResult(
                submitted_effect_count=submitted,
                failures=tuple(failures),
            )
        source = delivery.im_source
        if source is None:
            return WebhookIngressSagaResult(
                submitted_effect_count=submitted, failures=tuple(failures)
            )
        profile = source.profile
        for intent in self._planner.plan(
            endpoint_record.config,
            committed,
            connection_name=profile.connection_name,
            agent_identity=profile.agent_identity,
        ):
            if profile.connection_name != intent.connection_name:
                raise ValueError(
                    "IM webhook parser changed the frozen conversation namespace"
                )
            frozen_event = intent.event.model_copy(
                update={
                    "source_account_identity": IMAccountPermissionIdentity(
                        principal=source.account.account_identity,
                        service=source.account.service_identity,
                    )
                }
            )
            event = await self._enrich(profile, frozen_event)
            if event.source_account_identity != frozen_event.source_account_identity:
                raise ValueError(
                    "IM webhook enrichment changed the frozen account identity"
                )
            try:
                ingress_result = await CommunicationIngressService(
                    runtime,
                    workspaces=self._workspaces,
                    approval_grants=self._approval_grants,
                    always_allow=self._always_allow,
                    refused_inputs=self._refused_inputs,
                ).ingest_provider_event(profile, event, occurred_at=committed.meta.at)
            except InboundEventRefused as refusal:
                if refusal.kind is InboundEventRefusalKind.DISCOVERY_PRESERVATION:
                    # It can be kept later, so the delivery stays.
                    raise
                if (
                    isinstance(refusal, AnswerNotTaken)
                    and self._tell_untaken is not None
                ):
                    self._tell_untaken(profile, event.chat_id, refusal)
                failures.append(
                    WebhookIngressFailure(
                        kind=WebhookIngressFailureKind.INGRESS_REFUSED,
                        endpoint_id=str(delivery.endpoint_id),
                        caused_by=str(committed.meta.id),
                        match_count=0,
                        error_type=refusal.kind.value,
                        error_message=refusal.detail,
                    )
                )
                continue
            if ingress_result is None:
                failures.append(
                    WebhookIngressFailure(
                        kind=WebhookIngressFailureKind.INGRESS_POLICY_REJECTED,
                        endpoint_id=str(
                            im_session_endpoint_id(
                                endpoint_record.config.provider,
                                intent.connection_name,
                                event.chat_id,
                            )
                        ),
                        caused_by=str(committed.meta.id),
                        match_count=0,
                        error_type=ingress_rejection_reason(event) or "",
                    )
                )
                continue
            submitted += ingress_result.submitted_effect_count
            if ingress_result.route_count != 1 and not ingress_result.preserved:
                failures.append(
                    WebhookIngressFailure(
                        kind=(
                            WebhookIngressFailureKind.ENDPOINT_UNBOUND
                            if ingress_result.route_count == 0
                            else WebhookIngressFailureKind.ENDPOINT_AMBIGUOUS
                        ),
                        endpoint_id=str(
                            im_session_endpoint_id(
                                endpoint_record.config.provider,
                                intent.connection_name,
                                intent.event.chat_id,
                            )
                        ),
                        caused_by=str(committed.meta.id),
                        match_count=ingress_result.route_count,
                    )
                )
        return WebhookIngressSagaResult(
            submitted_effect_count=submitted,
            failures=tuple(failures),
        )


def _effect_command_id(committed: Message, *parts: str) -> CommandId:
    digest = derive_intent_digest(
        "committed-webhook-effect",
        str(committed.meta.id),
        *parts,
    )
    return CommandId(f"webhook-effect:{digest}")


def _target_id(context_id: str, subscription_id: str) -> WebhookTargetId:
    return WebhookTargetId(
        derive_intent_digest(
            "webhook-target",
            str(context_id),
            str(subscription_id),
        )
    )


async def _record_target_outcome(
    runtime: WebhookIngressSagaRuntime,
    committed: Message,
    outcome: WebhookTargetOutcome,
) -> None:
    command_id = _effect_command_id(
        committed,
        "target-outcome",
        str(outcome.target_id),
    )
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=RECORD_WEBHOOK_TARGET_OUTCOME,
            data=RecordWebhookTargetOutcome(
                received_message_id=committed.meta.id,
                outcome=outcome,
                message_id=derive_message_id(command_id, 0),
                occurred_at=committed.meta.at,
            ),
        )
    )


__all__ = [
    "CommittedIMIngressEnricher",
    "CommittedWebhookIngressPlanner",
    "CommittedWebhookIngressSaga",
    "WebhookIngressFailure",
    "WebhookIngressFailureKind",
    "WebhookIngressSagaResult",
    "WebhookIngressSagaRuntime",
]
