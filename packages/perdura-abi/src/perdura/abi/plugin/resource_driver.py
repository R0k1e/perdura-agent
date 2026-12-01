"""Resource driver capabilities implemented by plugins."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import ClassVar, Protocol, TypeVar, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonValue
from pydantic import BaseModel, ConfigDict

type DeviceCallable = Callable[..., Awaitable[object]]


class HeldResource(BaseModel):
    """One session a host-resident driver holds for a Task, as its Handle names it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str
    identity: tuple[tuple[str, JsonValue], ...]


@runtime_checkable
class FDResource(Protocol):
    resource_type: ClassVar[str]

    async def close(self) -> None: ...


_ResourceT = TypeVar("_ResourceT", bound=FDResource)


class ResourceDriver(Protocol[_ResourceT]):
    resource_type: str

    async def open(
        self, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> FDResource: ...

    async def read(
        self,
        resource: _ResourceT,
        args: dict[str, object],
        ctx: StepKernelCtx,
        /,
    ) -> object: ...

    async def write(
        self,
        resource: _ResourceT,
        args: dict[str, object],
        ctx: StepKernelCtx,
        /,
    ) -> object: ...

    async def close(self, resource: _ResourceT, ctx: StepKernelCtx, /) -> None:
        return None


__all__ = ["DeviceCallable", "FDResource", "HeldResource", "ResourceDriver"]
