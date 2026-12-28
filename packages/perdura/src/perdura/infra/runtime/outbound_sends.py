"""Run the outbound sends of each Context, one after another, as Operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.permission import PermissionDeniedError
from perdura.app.im_activation_completion import im_activation_completion
from perdura.app.provider_request import (
    DeliveryResourceReader,
    FailedAttempt,
    ProviderSendPortResolver,
    ProviderSendRequest,
    ProviderSendResult,
    SecretResolvers,
    provider_send_request,
)
from perdura.infra.runtime.effects.running import (
    EffectContexts,
    EffectRow,
)
from perdura.kernel.communication.messages import (
    ProviderTarget,
    delivery_provider_name,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.rows import DELIVERY_BREAKER
from perdura.kernel.delivery.models import (
    DeliveryBreaker,
    DeliveryError,
    ProviderReceipt,
)
from perdura.kernel.delivery.send_rows import sends_in_turn
from perdura.kernel.delivery.sends import Send
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.syscall.commands import (
    OperationEnd,
    OperationPostponed,
    RecordOperation,
)
from perdura.primitive.identities import ContextId, OccurredAt, OperationId

_INTERRUPTED = DeliveryError(
    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
    detail="the process stopped while this provider attempt was in flight",
    possibly_delivered=True,
)


class SendRuntime(EffectContexts, Protocol):
    def new_deadline(self) -> LocalDeadline: ...

    def command_time(self) -> OccurredAt: ...

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None: ...


class SendTransports(Protocol):
    """The transport of a send, prepared before its attempt, and its policy."""

    async def prepare(self, state: ContextNow, target: ProviderTarget) -> None: ...

    def __call__(
        self, provider: str, *, state: ContextNow, target: ProviderTarget
    ) -> DeliveryPolicy: ...


def _after_attempt(
    breaker: DeliveryBreaker,
    result: ProviderSendResult,
    now: OccurredAt,
    policy: DeliveryPolicy,
) -> DeliveryBreaker:
    """The first attempt after a pause probes the provider on its own."""
    if isinstance(result, ProviderReceipt) or (
        not result.error.retryable and breaker.opened_until is not None
    ):
        return DeliveryBreaker(provider=breaker.provider)
    if not result.error.retryable:
        return breaker
    failures = breaker.failures + 1
    opened_until = (
        OccurredAt(now + policy.breaker_open_seconds)
        if breaker.opened_until is not None
        or failures >= policy.breaker_failure_threshold
        else None
    )
    return DeliveryBreaker(
        provider=breaker.provider, failures=failures, opened_until=opened_until
    )


class OutboundSends:
    """The one loop that sends the Messages of a Context to external recipients."""

    def __init__(
        self,
        *,
        runtime: SendRuntime,
        providers: ProviderSendPortResolver,
        resources: DeliveryResourceReader,
        transports: SendTransports,
        secret_resolvers: SecretResolvers,
    ) -> None:
        self._runtime = runtime
        self._providers = providers
        self._resources = resources
        self._transports = transports
        self._secret_resolvers = secret_resolvers
        self._locks: dict[ContextId, anyio.Lock] = {}
        self._bulkheads: dict[str, anyio.Semaphore] = {}

    async def reconcile(
        self,
        context_id: ContextId,
        *,
        after_send: Callable[[ContextId], Awaitable[object]] | None = None,
    ) -> OccurredAt | None:
        """Make every send that is due, and say when the next one will be."""

        async with self._locks.setdefault(context_id, anyio.Lock()):
            while True:
                await self._end_activations(context_id)
                current, waiting = await self._runtime.read(
                    context_id, lambda rows: (context_now(rows), sends_in_turn(rows))
                )
                waits: list[OccurredAt] = []
                for send in waiting:
                    if await self._attempt_when_due(current, send, waits):
                        if after_send is not None:
                            await after_send(context_id)
                        break
                else:
                    return min(waits, default=None)

    async def _attempt_when_due(
        self, current: ContextNow, send: Send, waits: list[OccurredAt]
    ) -> bool:
        """Whether the send advanced. A connection wakes its own waiters."""

        context_id, target = current.record.context_id, send.delivery.provider_target
        row = EffectRow(
            self._runtime,
            context_id,
            send.operation.operation_id,
            request=None,
            clock=self._runtime.command_time,
        )
        if send.operation.phase is OperationPhase.EXECUTING:
            # Only this loop attempts a send, so nobody goes on with this one.
            await row.end(
                OperationPostponed(
                    error=_INTERRUPTED, next_attempt_at=self._runtime.command_time()
                )
                if self._providers(target).supports_idempotency
                else _failed(_INTERRUPTED)
            )
            return True
        now = self._runtime.command_time()
        provider = delivery_provider_name(target)
        breaker = await self._runtime.read(
            context_id, lambda rows: rows.get(DELIVERY_BREAKER, provider)
        ) or DeliveryBreaker(provider=provider)
        due = max(
            send.delivery.next_attempt_at or OccurredAt(0),
            breaker.opened_until or OccurredAt(0),
        )
        if due > now:
            waits.append(due)
            return False
        await self._transports.prepare(current, target)
        policy = self._transports(provider, state=current, target=target)
        # All that can go wrong before the provider is asked goes wrong before the
        # start is recorded, so it never reads as a send that may have arrived.
        try:
            request = await provider_send_request(
                self._runtime,
                current,
                send,
                resources=self._resources,
                secret_resolvers=self._secret_resolvers,
            )
        except PermissionDeniedError as error:
            await row.end(
                _failed(
                    DeliveryError(
                        category=DeliveryErrorCategory.POLICY,
                        detail=error.refusal,
                    )
                )
            )
            return True
        except (LookupError, OSError, ResourceNotRegistered) as error:
            await row.end(
                _failed(
                    DeliveryError(
                        category=DeliveryErrorCategory.VALIDATION,
                        detail=f"Delivery file could not be read: {error}",
                    )
                )
            )
            return True
        bulkhead = self._bulkheads.setdefault(
            provider, anyio.Semaphore(policy.bulkhead_max_concurrency)
        )
        async with bulkhead:
            if self._providers(target).defer(request):
                return False
            await row.start(None)
            result = await self._ask(request, policy)
        finished = self._runtime.command_time()
        updated = _after_attempt(breaker, result, finished, policy)
        with anyio.CancelScope(shield=True):
            await row.end(
                self._stage(
                    result,
                    policy.retry_delay_after(send.delivery.attempts + 1),
                    now=finished,
                    not_before=updated.opened_until or OccurredAt(0),
                    repeatable=self._providers(target).supports_idempotency,
                ),
                breaker=updated,
            )
        return True

    @staticmethod
    def _stage(
        result: ProviderSendResult,
        delay: float | None,
        *,
        now: OccurredAt,
        not_before: OccurredAt,
        repeatable: bool,
    ) -> OperationEnd | OperationPostponed:
        """What an attempt leaves: the end of its send, or the next attempt.

        One that may have arrived is repeated only by a gateway that promises
        to deliver it once under the same key.
        """

        if isinstance(result, ProviderReceipt):
            return OperationEnd(
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value=result.model_dump(mode="json")),
            )
        error = result.error
        if (
            delay is None
            or not error.retryable
            or (error.possibly_delivered and not repeatable)
        ):
            return _failed(error)
        wait = max(delay, result.retry_after_seconds or 0)
        return OperationPostponed(
            error=error, next_attempt_at=max(OccurredAt(now + wait), not_before)
        )

    async def _ask(
        self, request: ProviderSendRequest, policy: DeliveryPolicy
    ) -> ProviderSendResult:
        try:
            with anyio.fail_after(policy.timeout_seconds):
                return await self._providers(request.provider_target).send(
                    request, idempotency_key=str(request.operation_id)
                )
        except TimeoutError:
            return FailedAttempt(
                error=DeliveryError(
                    category=DeliveryErrorCategory.TIMEOUT,
                    detail=(
                        "provider delivery attempt timed out; "
                        f"provider={delivery_provider_name(request.provider_target)!r} "
                        f"timeout_seconds={policy.timeout_seconds!r}"
                    ),
                    possibly_delivered=True,
                )
            )

    async def _end_activations(self, context_id: ContextId) -> None:
        """End each IM activation whose greeting has been answered."""

        while True:
            completion = await im_activation_completion(
                context_id, self._runtime.command_time(), self._runtime
            )
            if completion is None:
                return
            await self._runtime.submit_if_operation_pending(
                context_id,
                RecordOperation.model_validate(completion.data).operation_id,
                completion,
                deadline=self._runtime.new_deadline(),
            )


def _failed(error: DeliveryError) -> OperationEnd:
    return OperationEnd(
        outcome=OperationOutcome.OUTCOME_UNKNOWN
        if error.possibly_delivered
        else OperationOutcome.FAILED,
        error=error.recorded(),
    )


__all__ = ["OutboundSends", "SendRuntime", "SendTransports"]
