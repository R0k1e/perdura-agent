"""Pending approval calls release promptly when their Host stops."""

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import LivedContext, open_lived_context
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
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import LogPosition, MessageId

pytestmark = pytest.mark.anyio


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    lived = await open_lived_context(tmp_path / "domain.db")
    yield lived
    await lived.close()


class _Unanswered:
    """No commit arrives while the call waits."""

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


class _Broken:
    def __init__(self, failure: Exception) -> None:
        self._failure = failure

    async def receive(self) -> LogPosition:
        raise self._failure

    async def aclose(self) -> None:
        pass


def _is_live(rows: RowReader) -> None:
    """The call's own check, when its source is live."""


async def test_host_stop_ends_the_pending_call_and_joins_its_subscription(
    context: LivedContext,
) -> None:
    coordinator = ContextAdmissionCoordinator()
    subscription = _Unanswered()
    stop = ProviderStop()
    failures = []

    async def wait() -> None:
        try:
            await finish_posted_approvals(
                coordinator=coordinator,
                contexts=context,
                context_id=CONTEXT,
                validate_source=_is_live,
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
            # The wait holds no admission: another call can still be admitted.
            async with coordinator.hold():
                stop.set()
    assert subscription.finished.is_set()
    [failure] = failures
    assert not isinstance(failure, PermissionUnavailableError)


@pytest.mark.parametrize("bound", (False, True))
async def test_subscription_failure_keeps_its_original_exception(
    context: LivedContext, bound: bool
) -> None:
    failure = LookupError("subscription failed")

    async def wait() -> None:
        with pytest.raises(LookupError) as caught:
            await finish_posted_approvals(
                coordinator=ContextAdmissionCoordinator(),
                contexts=context,
                context_id=CONTEXT,
                validate_source=_is_live,
                subscription=_Broken(failure),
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


async def test_a_dead_approval_source_stays_a_structural_refusal(
    context: LivedContext,
) -> None:
    def closed(rows: RowReader) -> None:
        raise ContextCommandRefused("the originating context is closed")

    with pytest.raises(PermissionUnavailableError) as caught:
        await finish_posted_approvals(
            coordinator=ContextAdmissionCoordinator(),
            contexts=context,
            context_id=CONTEXT,
            validate_source=closed,
            subscription=_Broken(AssertionError("refused before the next advance")),
            message_ids=(MessageId("pending-approval"),),
            requirements=(),
            disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        )
    assert caught.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
