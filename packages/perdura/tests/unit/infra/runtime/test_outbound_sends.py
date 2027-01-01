"""Each send of a Context is made once, tried again only when it did not arrive."""

from __future__ import annotations

import gc
from pathlib import Path

import anyio
import pytest
from helpers.context_store import reopen_context_store
from helpers.outbound_sends import (
    ONE_TRY,
    SENDING_CONTEXT,
    AnsweringGateway,
    SendingContexts,
    requested_send,
    sending_context,
    sending_contexts,
    sending_host,
    state_requests,
)
from helpers.secret_resolver import secret_resolver_from_mapping
from helpers.work_counters import async_executed_lines
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.plugin.security import OpaqueSecretRef, SecretResolverPort
from perdura.app.provider_request import (
    FailedAttempt,
    ProviderSendResult,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.rows import INPUT, ContextTransaction
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.delivery.models import (
    DeliveryError,
    ProviderReceipt,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    StepId,
)

pytestmark = pytest.mark.anyio

_THREE_TRIES = DeliveryPolicy(
    timeout_seconds=5.0, max_attempts=3, backoff_seconds=(10.0, 60.0)
)


def _not_sent(retry_after: float | None = None) -> FailedAttempt:
    return FailedAttempt(
        error=DeliveryError(
            category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
            detail="connection refused",
        ),
        retry_after_seconds=retry_after,
    )


def _delivered(receipt: str = "receipt-1") -> ProviderReceipt:
    return ProviderReceipt(receipt_id=receipt)


async def test_a_send_is_made_once_with_its_message_and_its_files(
    tmp_path: Path,
) -> None:
    digest = ResourceDigest("a" * 64)
    runtime = await sending_contexts(
        tmp_path,
        sending_context(
            requested_send("1"),
            attachments=({"resource_id": "resource-1", "name": "report.txt"},),
            resources=(
                ResourceRecord(
                    resource_id=ResourceId("resource-1"),
                    digest=digest,
                    size=ByteCount(4),
                    media_type=MediaType("text/plain"),
                    locator=canonical_resource_locator(digest),
                ),
            ),
        ),
    )
    gateway = AnsweringGateway(_delivered())
    host = sending_host(runtime, gateway)

    assert await host.reconcile(SENDING_CONTEXT) is None
    assert await host.reconcile(SENDING_CONTEXT) is None

    ((request, _),) = gateway.sent
    assert request.content.model_dump() == {"kind": "text", "text": "hello"}
    (attachment,) = request.attachments
    assert (attachment.attachment.name, attachment.content) == ("report.txt", b"data")
    assert (await runtime.send()).receipt == _delivered()


async def test_a_send_that_did_not_arrive_is_tried_again_when_it_is_due(
    tmp_path: Path,
) -> None:
    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    gateway = AnsweringGateway(_not_sent(), _not_sent(retry_after=90), _delivered())
    host = sending_host(runtime, gateway, _THREE_TRIES)

    assert await host.reconcile(SENDING_CONTEXT) == 20.0
    assert await host.reconcile(SENDING_CONTEXT) == 20.0
    assert len(gateway.sent) == 1

    runtime.now = OccurredAt(20.0)
    # The gateway asked for a longer pause than the policy has.
    assert await host.reconcile(SENDING_CONTEXT) == 110.0
    runtime.now = OccurredAt(110.0)
    # A new Host reads the attempts already made and the time from the row.
    assert (
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
        is None
    )

    assert (await runtime.send()).delivered
    assert [request.attempt for request, _ in gateway.sent] == [1, 2, 3]
    assert len({key for _, key in gateway.sent}) == 1


async def test_what_waits_for_one_send_goes_on_before_the_next(tmp_path: Path) -> None:
    runtime = await sending_contexts(
        tmp_path,
        sending_context(
            requested_send("1"),
            requested_send("2", endpoint_id=EndpointId("im:slack:work:other")),
        ),
    )
    gateway = AnsweringGateway(_delivered(), _delivered("receipt-2"))
    made: list[int] = []

    async def after_send(_context_id: ContextId) -> None:
        made.append(len(gateway.sent))

    await sending_host(runtime, gateway).reconcile(
        SENDING_CONTEXT, after_send=after_send
    )
    assert made == [1, 2]


async def test_a_later_send_of_the_same_code_waits_until_the_earlier_one_ended(
    tmp_path: Path,
) -> None:
    other = EndpointId("im:slack:work:other")
    # The names do not sort in the order the Messages were posted.
    runtime = await sending_contexts(
        tmp_path,
        sending_context(
            requested_send("b"),
            requested_send("a"),
            requested_send("elsewhere", endpoint_id=other),
            code_run_id="code-1",
        ),
    )
    gateway = AnsweringGateway(
        _not_sent(), _delivered("1"), _delivered("2"), _delivered("3")
    )
    host = sending_host(runtime, gateway, _THREE_TRIES)

    due = await host.reconcile(SENDING_CONTEXT)
    assert due is not None
    assert (await runtime.send("elsewhere")).delivered
    assert not (await runtime.send("a")).delivery.attempts

    runtime.now = due
    assert await host.reconcile(SENDING_CONTEXT) is None
    assert [key for _, key in gateway.sent] == [
        "send-b",
        "send-elsewhere",
        "send-b",
        "send-a",
    ]


@pytest.mark.parametrize(
    ("policy", "category"),
    [
        (ONE_TRY, DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
        (_THREE_TRIES, DeliveryErrorCategory.VALIDATION),
    ],
    ids=["no attempt left", "a refusal that stays"],
)
async def test_a_send_that_cannot_arrive_ends_failed(
    tmp_path: Path, policy: DeliveryPolicy, category: DeliveryErrorCategory
) -> None:
    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    error = DeliveryError(category=category, detail="no")
    gateway = AnsweringGateway(FailedAttempt(error=error))

    assert (
        await sending_host(runtime, gateway, policy).reconcile(SENDING_CONTEXT) is None
    )

    assert (await runtime.send()).operation.outcome is OperationOutcome.FAILED
    assert (await runtime.send()).error == error


async def test_a_send_that_may_have_arrived_is_never_made_again(tmp_path: Path) -> None:
    async def answers_too_late() -> ProviderSendResult:
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    gateway = AnsweringGateway(answers_too_late)
    policy = _THREE_TRIES.model_copy(update={"timeout_seconds": 0.01})

    assert (
        await sending_host(runtime, gateway, policy).reconcile(SENDING_CONTEXT) is None
    )
    assert (
        await sending_host(runtime, gateway, policy).reconcile(SENDING_CONTEXT) is None
    )

    assert len(gateway.sent) == 1
    assert (await runtime.send()).operation.outcome is OperationOutcome.OUTCOME_UNKNOWN


async def test_a_host_that_stopped_during_a_send_leaves_it_unknown(
    tmp_path: Path,
) -> None:
    started = anyio.Event()

    async def never_answers() -> ProviderSendResult:
        started.set()
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    async with anyio.create_task_group() as host:
        host.start_soon(
            sending_host(runtime, AnsweringGateway(never_answers)).reconcile,
            SENDING_CONTEXT,
        )
        await started.wait()
        host.cancel_scope.cancel()
    assert (await runtime.send()).operation.phase is OperationPhase.EXECUTING

    gateway = AnsweringGateway()
    assert (
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
        is None
    )

    assert gateway.sent == []
    assert (await runtime.send()).operation.outcome is OperationOutcome.OUTCOME_UNKNOWN


async def test_a_gateway_that_promises_idempotency_is_asked_again(
    tmp_path: Path,
) -> None:
    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    unknown = FailedAttempt(
        error=DeliveryError(
            category=DeliveryErrorCategory.TIMEOUT,
            detail="no answer",
            possibly_delivered=True,
        )
    )
    gateway = AnsweringGateway(unknown, _delivered("lost"), _delivered())
    gateway.supports_idempotency = True

    assert (
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
        == 20.0
    )
    runtime.now = OccurredAt(20.0)
    # The Host stops after the second attempt, before its end is kept.
    runtime.lose_the_next_end = True
    with pytest.raises(ConnectionError):
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
    assert (
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
        is None
    )

    assert len(gateway.sent) == 3
    assert len({key for _, key in gateway.sent}) == 1
    assert (await runtime.send()).receipt == _delivered()


async def test_a_send_whose_end_was_lost_is_not_made_again(tmp_path: Path) -> None:
    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    runtime.lose_the_next_end = True
    gateway = AnsweringGateway(_delivered())
    host = sending_host(runtime, gateway)

    with pytest.raises(ConnectionError):
        await host.reconcile(SENDING_CONTEXT)
    assert await host.reconcile(SENDING_CONTEXT) is None

    assert len(gateway.sent) == 1
    assert (await runtime.send()).operation.outcome is OperationOutcome.OUTCOME_UNKNOWN


async def test_a_send_whose_file_is_gone_ends_without_asking_the_gateway(
    tmp_path: Path,
) -> None:
    digest = ResourceDigest("a" * 64)
    runtime = await sending_contexts(
        tmp_path,
        sending_context(
            requested_send("1"),
            attachments=({"resource_id": "gone", "name": "gone.txt"},),
            resources=(
                ResourceRecord(
                    resource_id=ResourceId("gone"),
                    digest=digest,
                    size=ByteCount(4),
                    media_type=MediaType("text/plain"),
                    locator=canonical_resource_locator(digest),
                ),
            ),
        ),
    )
    gateway = AnsweringGateway()

    assert (
        await sending_host(runtime, gateway, _THREE_TRIES).reconcile(SENDING_CONTEXT)
        is None
    )

    assert gateway.sent == []
    assert (await runtime.send()).operation.outcome is OperationOutcome.FAILED


async def test_the_gateway_gets_a_secret_the_context_keeps_as_a_reference(
    tmp_path: Path,
) -> None:
    text = f"token {OpaqueSecretRef(name='api_token')}"
    runtime = await sending_contexts(
        tmp_path, sending_context(requested_send("1"), text=text)
    )
    asked: list[ContextId] = []

    async def resolver(state: ContextNow) -> SecretResolverPort:
        asked.append(state.record.context_id)
        return secret_resolver_from_mapping({"api_token": "stored-value"})

    gateway = AnsweringGateway(_delivered())
    assert (
        await sending_host(runtime, gateway, secrets=resolver).reconcile(
            SENDING_CONTEXT
        )
        is None
    )

    ((request, _),) = gateway.sent
    assert request.content.model_dump() == {
        "kind": "text",
        "text": "token stored-value",
    }
    assert asked == [SENDING_CONTEXT]
    kept = await runtime.stores[SENDING_CONTEXT].everything()
    assert not any("stored-value" in str(row) for rows in kept.values() for row in rows)


async def test_a_send_named_after_another_context_gets_no_secret(
    tmp_path: Path,
) -> None:
    runtime = await sending_contexts(
        tmp_path,
        sending_context(
            requested_send("1"),
            text=str(OpaqueSecretRef(name="api_token")),
            origin=CommunicationOrigin(
                context_id=ContextId("foreign"),
                run_id=RunId("run"),
                step_id=StepId("run-0:step-0"),
            ),
        ),
    )
    gateway = AnsweringGateway()

    with pytest.raises(RuntimeError):
        await sending_host(runtime, gateway).reconcile(SENDING_CONTEXT)

    assert gateway.sent == []
    assert (await runtime.send()).operation.phase is OperationPhase.REQUEST_COMMITTED


async def test_a_provider_pause_outlasts_the_host(tmp_path: Path) -> None:
    runtime = await sending_contexts(tmp_path, sending_context(requested_send("1")))
    gateway = AnsweringGateway(_not_sent(), _delivered())
    policy = ONE_TRY.model_copy(
        update={"breaker_failure_threshold": 1, "breaker_open_seconds": 30.0}
    )
    await sending_host(runtime, gateway, policy).reconcile(SENDING_CONTEXT)
    assert (await runtime.send()).operation.outcome is OperationOutcome.FAILED
    await runtime.stores[SENDING_CONTEXT].log.close()

    store = await reopen_context_store(
        tmp_path / f"{SENDING_CONTEXT}.db", context_id=SENDING_CONTEXT
    )
    try:
        restarted = SendingContexts({SENDING_CONTEXT: store})
        restarted.now = OccurredAt(20.0)
        second = requested_send("2")
        _, (_, *new) = sending_context(second)

        def post(tx: ContextTransaction) -> None:
            tx.put(*new)
            state_requests(tx, waiting=[second])

        await store.step(post)
        host = sending_host(restarted, gateway, policy)
        assert await host.reconcile(SENDING_CONTEXT) == 40.0
        assert len(gateway.sent) == 1
        restarted.now = OccurredAt(40.0)
        assert await host.reconcile(SENDING_CONTEXT) is None
        assert (await restarted.send("2")).delivered
    finally:
        await store.log.close()


async def test_a_failing_gateway_is_left_alone_until_its_pause_is_over(
    tmp_path: Path,
) -> None:
    runtime = await sending_contexts(
        tmp_path, sending_context(requested_send("1"), requested_send("2"))
    )
    gateway = AnsweringGateway(_not_sent(), _delivered(), _delivered())
    policy = ONE_TRY.model_copy(
        update={"breaker_failure_threshold": 1, "breaker_open_seconds": 30.0}
    )
    host = sending_host(runtime, gateway, policy)

    assert await host.reconcile(SENDING_CONTEXT) == 40.0
    assert len(gateway.sent) == 1
    assert (await runtime.send("2")).operation.phase is OperationPhase.REQUEST_COMMITTED

    runtime.now = OccurredAt(40.0)
    assert await host.reconcile(SENDING_CONTEXT) is None
    assert (await runtime.send("2")).delivered


async def test_a_gateway_gets_no_more_sends_at_once_than_it_allows(
    tmp_path: Path,
) -> None:
    names = ("1", "2", "3")
    contexts = {name: ContextId(f"context-{name}") for name in names}
    runtime = await sending_contexts(
        tmp_path,
        *(
            sending_context(requested_send(n, contexts[n]), context_id=contexts[n])
            for n in names
        ),
    )
    active, most = 0, 0
    full, go_on = anyio.Event(), anyio.Event()

    async def holds() -> ProviderSendResult:
        nonlocal active, most
        active += 1
        most = max(most, active)
        if active == 2:
            full.set()
        await go_on.wait()
        active -= 1
        return _delivered()

    host = sending_host(
        runtime,
        AnsweringGateway(holds, holds, holds),
        ONE_TRY.model_copy(update={"bulkhead_max_concurrency": 2}),
    )
    async with anyio.create_task_group() as tasks:
        for context_id in contexts.values():
            tasks.start_soon(host.reconcile, context_id)
        await full.wait()
        await anyio.wait_all_tasks_blocked()
        # The one that waits has not started: a stop now leaves it unsent.
        assert sorted([(await runtime.send(n)).operation.phase for n in names]) == [
            OperationPhase.EXECUTING,
            OperationPhase.EXECUTING,
            OperationPhase.REQUEST_COMMITTED,
        ]
        go_on.set()
    assert most == 2
    assert all([(await runtime.send(name)).delivered for name in names])


async def _work_over_settled_sends(path: Path, size: int) -> int:
    settled = tuple(
        requested_send(f"{index:06d}").model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.SUCCEEDED,
                "terminal_message_id": MessageId(f"ended-{index:06d}"),
                "terminal_at": OccurredAt(2.0),
                "result": SyscallResult(value=_delivered().model_dump(mode="json")),
            }
        )
        for index in range(size)
    )
    path.mkdir()
    runtime = await sending_contexts(path, sending_context(*settled))
    host = sending_host(runtime, AnsweringGateway())
    await host.reconcile(SENDING_CONTEXT)
    gc.collect()
    gc.disable()
    try:
        return await async_executed_lines(lambda: host.reconcile(SENDING_CONTEXT))
    finally:
        gc.enable()


async def test_settled_sends_cost_the_loop_nothing(tmp_path: Path) -> None:
    many = await _work_over_settled_sends(tmp_path / "many", 2000)
    assert many == await _work_over_settled_sends(tmp_path / "few", 20)


async def test_the_code_that_sent_learns_how_it_ended(tmp_path: Path) -> None:
    runtime = await sending_contexts(
        tmp_path,
        sending_context(requested_send("1"), requested_send("2"), code_run_id="run-1"),
    )
    gateway = AnsweringGateway(
        FailedAttempt(
            error=DeliveryError(category=DeliveryErrorCategory.VALIDATION, detail="no")
        ),
        _delivered(),
    )

    await sending_host(runtime, gateway).reconcile(SENDING_CONTEXT)

    store = runtime.stores[SENDING_CONTEXT]
    waiting = await store.read(lambda rows: rows.where(INPUT, "unclaimed", "1"))
    told = await store.read(read_sections)
    assert len(waiting) == 2
    assert [entry.text.split(":")[0] for entry in told.tail] == [
        "communication.delivery_abandoned",
        "communication.delivery_succeeded",
    ]


async def test_a_pause_between_attempts_tells_nobody(tmp_path: Path) -> None:
    runtime = await sending_contexts(
        tmp_path, sending_context(requested_send("1"), code_run_id="run-1")
    )

    await sending_host(runtime, AnsweringGateway(_not_sent()), _THREE_TRIES).reconcile(
        SENDING_CONTEXT
    )

    store = runtime.stores[SENDING_CONTEXT]
    assert await store.read(lambda rows: rows.all(INPUT)) == ()
    assert (await runtime.send()).delivery.last_error == _not_sent().error
