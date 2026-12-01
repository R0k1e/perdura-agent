"""Pending approval calls release promptly when their Host stops."""

from pathlib import Path

import anyio
import pytest
from helpers.native_run_communication import families
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.provider_stream_liveness import ProviderStop, bind_provider_stop
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.primitive.identities import LogPosition, MessageId


class PendingSubscription:
    def __init__(self) -> None:
        self.started = anyio.Event()
        self.finished = anyio.Event()

    async def receive(self) -> LogPosition:
        self.started.set()
        try:
            await anyio.sleep_forever()
        finally:
            self.finished.set()
        raise AssertionError("An unanswered subscription cannot produce a log advance")

    async def aclose(self) -> None:
        pass


@pytest.mark.anyio
async def test_host_stop_ends_the_pending_call_and_joins_its_subscription(
    tmp_path: Path,
):
    context, _, _ = families(tmp_path)
    coordinator = ContextAdmissionCoordinator()
    subscription = PendingSubscription()
    stop = ProviderStop()
    failures = []

    async def snapshot():
        return context.state

    def validate_source(state):
        coordinator.require_held()
        assert state is context.state

    async def wait():
        try:
            await finish_posted_approvals(
                coordinator=coordinator,
                snapshot=snapshot,
                validate_source=validate_source,
                subscription=subscription,
                message_ids=(MessageId("pending-approval"),),
                requirements=(),
                disclosure=PUBLIC_PERMISSION_DISCLOSURE,
            )
        except AuthorizationWaitSuspended as error:
            failures.append(error)

    with bind_provider_stop(stop):
        async with anyio.create_task_group() as group:
            group.start_soon(wait)
            await subscription.started.wait()
            assert not coordinator.held_by_current_task()
            stop.set()
    assert subscription.finished.is_set()
    [failure] = failures
    assert isinstance(failure, AuthorizationWaitSuspended)
    assert not isinstance(failure, PermissionUnavailableError)


@pytest.mark.anyio
@pytest.mark.parametrize("bound", (False, True))
async def test_subscription_failure_keeps_its_original_exception(
    tmp_path: Path, bound: bool
):
    context, _, _ = families(tmp_path)
    failure = LookupError("subscription failed")

    class BrokenSubscription:
        async def receive(self) -> LogPosition:
            raise failure

        async def aclose(self) -> None:
            pass

    async def snapshot():
        return context.state

    async def wait():
        with pytest.raises(LookupError) as caught:
            await finish_posted_approvals(
                coordinator=ContextAdmissionCoordinator(),
                snapshot=snapshot,
                validate_source=lambda state: None,
                subscription=BrokenSubscription(),
                message_ids=(MessageId("pending-approval"),),
                requirements=(),
                disclosure=PUBLIC_PERMISSION_DISCLOSURE,
            )
        assert caught.value is failure

    if bound:
        with bind_provider_stop(ProviderStop()):
            await wait()
    else:
        await wait()


@pytest.mark.anyio
async def test_a_dead_approval_source_stays_a_structural_refusal(tmp_path: Path):
    context, _, _ = families(tmp_path)

    async def snapshot():
        return context.state

    def validate_source(state):
        assert state is context.state
        raise ContextCommandRefused("the originating context is closed")

    class UnusedSubscription:
        async def receive(self) -> LogPosition:
            raise AssertionError("a dead source is refused before the next advance")

        async def aclose(self) -> None:
            pass

    with pytest.raises(PermissionUnavailableError) as caught:
        await finish_posted_approvals(
            coordinator=ContextAdmissionCoordinator(),
            snapshot=snapshot,
            validate_source=validate_source,
            subscription=UnusedSubscription(),
            message_ids=(MessageId("pending-approval"),),
            requirements=(),
            disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        )
    assert caught.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
