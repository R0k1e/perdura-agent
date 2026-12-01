"""Typed refusing ports for fixtures that do not launch or read file policy."""

from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Literal

from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.kernel.context.file_permissions import CurrentFilePolicy


def reject_unused_execution_profile(
    policy: CurrentFilePolicy,
) -> ExecutionFilesystemPlan:
    raise AssertionError("This fixture exercises metadata, not process launch")


class _UnusedFilePolicy(AbstractAsyncContextManager[CurrentFilePolicy]):
    async def __aenter__(self) -> CurrentFilePolicy:
        raise AssertionError("This metadata fixture does not read file policy")

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        return False


def reject_unused_file_policy() -> AbstractAsyncContextManager[CurrentFilePolicy]:
    return _UnusedFilePolicy()
