"""Pending approval calls release promptly when their Host stops."""

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from helpers.code_call_cards import require
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import AuthorizationWaitSuspended
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.provider_stream_liveness import ProviderStop, bind_provider_stop
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import InstanceId, LogPosition, MessageId

pytestmark = pytest.mark.anyio


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    context = await open_code_call_context(tmp_path)
    try:
        yield context
    finally:
        await context.held.close()


@pytest.fixture
async def pending(context: CodeCallContext) -> MessageId:
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/srv/perdura-outside/notes.txt",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    with pytest.raises(PermissionRequiredError) as asked:
        await require(context, requirement, reason="Write the notes")
    (card,) = asked.value.request_message_ids
    return card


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
    context: CodeCallContext,
    pending: MessageId,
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
                context_id=context.context_id,
                validate_source=_is_live,
                subscription=subscription,
                message_ids=(pending,),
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
    context: CodeCallContext, pending: MessageId, bound: bool
) -> None:
    failure = LookupError("subscription failed")

    async def wait() -> None:
        with pytest.raises(LookupError) as caught:
            await finish_posted_approvals(
                coordinator=ContextAdmissionCoordinator(),
                contexts=context,
                context_id=context.context_id,
                validate_source=_is_live,
                subscription=_Broken(failure),
                message_ids=(pending,),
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
    context: CodeCallContext,
    pending: MessageId,
) -> None:
    def closed(rows: RowReader) -> None:
        raise ContextCommandRefused("the originating context is closed")

    with pytest.raises(PermissionUnavailableError) as caught:
        await finish_posted_approvals(
            coordinator=ContextAdmissionCoordinator(),
            contexts=context,
            context_id=context.context_id,
            validate_source=closed,
            subscription=_Broken(AssertionError("refused before the next advance")),
            message_ids=(pending,),
            requirements=(),
            disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        )
    assert caught.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
