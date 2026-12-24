"""Actual OS delivery and shutdown retain their filesystem source boundary."""

import os
from pathlib import Path

import anyio
import pytest
from anyio.abc import TaskStatus
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.permission import FilesystemObjectExtent
from perdura.infra.runtime.native_notification import (
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID

pytestmark = pytest.mark.contract_family("runtime.handles")


# fseventsd loses or delays a file notification under host load and reports
# no flag, for longer than any observation budget once it is saturated. A
# watched root that moves is reported to its stream without that pipeline on
# macOS (RootChanged) and by the kernel on Linux (IN_MOVE_SELF), so moving the
# root proves each stream live through the real callback, independently of
# how busy the daemon is.
async def _receive_root_move(notifier: NativeNotifications) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            hints = await notifier.receive()
            if any(
                hint.source_token is None
                or (hint.source_token == "source" and hint.change is None)
                for hint in hints
            ):
                return


@pytest.mark.asyncio
async def test_native_notifications_deliver_after_each_acknowledged_start_and_close(
    tmp_path: Path,
) -> None:
    # Repeated real teardown regresses the macOS stream-pointer truncation at
    # FSEventStreamStop; no library or kernel notification is replaced here.
    for index in range(8):
        root = (tmp_path / str(index)).resolve()
        root.mkdir()
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            async with NativeNotifications(
                (NativeNotificationRoot("source", root),)
            ) as notifier:
                notifier.watch_directory("source", "", descriptor)
                root.rename(tmp_path / f"{index}-moved")
                await _receive_root_move(notifier)
            with pytest.raises(RuntimeError):
                await notifier.receive()
        finally:
            os.close(descriptor)


@pytest.mark.asyncio
async def test_cancellation_after_native_readiness_joins_before_a_new_watch(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "watched").resolve()
    root.mkdir()
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:

        async def watch(*, task_status: TaskStatus[None]) -> None:
            async with NativeNotifications(
                (NativeNotificationRoot("source", root),)
            ) as notifier:
                notifier.watch_directory("source", "", descriptor)
                task_status.started()
                await anyio.sleep_forever()

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as group:
                await group.start(watch)
                group.cancel_scope.cancel()
        async with NativeNotifications(
            (NativeNotificationRoot("source", root),)
        ) as replacement:
            replacement.watch_directory("source", "", descriptor)
            root.rename(tmp_path / "moved")
            await _receive_root_move(replacement)
    finally:
        os.close(descriptor)


@pytest.mark.asyncio
async def test_notification_hints_cannot_replace_a_retained_source(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "registered").resolve()
    root.mkdir()
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    target = resources.prepare_host_target(
        str(root), extent=FilesystemObjectExtent.DIRECTORY
    )
    lease = target.retain_directory(target.observe_route())
    target.close()
    with lease.borrow_descriptor() as borrowed:
        descriptor = os.dup(borrowed)
    try:
        async with NativeNotifications(
            (NativeNotificationRoot("source", root),)
        ) as notifier:
            notifier.watch_directory("source", "", descriptor)
            root.rename(tmp_path / "original")
            root.mkdir()
            await _receive_root_move(notifier)
            with pytest.raises(PermissionError):
                lease.require_current()
    finally:
        os.close(descriptor)
        lease.close()
        resources.close()
