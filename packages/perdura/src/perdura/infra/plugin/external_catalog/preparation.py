"""Frozen external-source acquisition and the existing object admission boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from urllib.parse import urlsplit

from perdura.abi.execution.context import (
    FilesystemSourcePort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.ownership import (
    INSTANCE_OWNER_ID,
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.app.plugin.external import (
    CapturedExternalPluginPackage,
    ExternalPluginCatalogSnapshot,
)
from perdura.primitive.identities import ContextId, InstanceId, OperationId, RunId
from pydantic import BaseModel, ConfigDict


class AcquisitionOwner(BaseModel):
    """The actual invocation that owns this ephemeral preparation and its leases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId
    context_id: ContextId
    run_id: RunId | None
    operation_id: OperationId

    @classmethod
    def from_context(cls, ctx: StepKernelCtx) -> AcquisitionOwner:
        return cls(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            run_id=ctx.run_id,
            operation_id=ctx.operation_id,
        )

    def require(self, ctx: StepKernelCtx) -> None:
        if self != self.from_context(ctx):
            raise PermissionError(
                "External source acquisition belongs to another invocation"
            )


@dataclass(frozen=True)
class PreparedSourceSearch:
    """One configured source selection, with no discovery performed in prepare."""

    owner: AcquisitionOwner
    requirements: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    execute: Callable[[StepKernelCtx], Awaitable[ExternalPluginCatalogSnapshot]]
    resources: tuple[FilesystemSourcePort, ...] = ()
    release: Callable[[], None] | None = None

    async def search(self, ctx: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
        self.owner.require(ctx)
        for resource in self.resources:
            resource.observe_route()
        await ctx.require_permissions(
            self.requirements,
            reason="Read the selected configured external Plugin sources",
            refusal_aliases=self.refusal_aliases,
            ownership=ctx.filesystem_ownership,
        )
        return await self.execute(ctx)

    def close(self) -> None:
        with ExitStack() as releases:
            if self.release is not None:
                releases.callback(self.release)
            for resource in self.resources:
                releases.callback(resource.close)


@dataclass(frozen=True)
class PreparedSourcePackage:
    """One verified source item, captured only when its effect is invoked."""

    owner: AcquisitionOwner
    requirements: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    execute: Callable[[StepKernelCtx], Awaitable[CapturedExternalPluginPackage]]
    resources: tuple[FilesystemSourcePort, ...] = ()
    release: Callable[[], None] | None = None

    async def capture(self, ctx: StepKernelCtx) -> CapturedExternalPluginPackage:
        self.owner.require(ctx)
        for resource in self.resources:
            resource.observe_route()
        await ctx.require_permissions(
            self.requirements,
            reason="Acquire the selected external Plugin package",
            refusal_aliases=self.refusal_aliases,
            ownership=ctx.filesystem_ownership,
        )
        return await self.execute(ctx)

    def close(self) -> None:
        with ExitStack() as releases:
            if self.release is not None:
                releases.callback(self.release)
            for resource in self.resources:
                releases.callback(resource.close)


def source_requirement(
    ctx: StepKernelCtx, *, identity: str, endpoint: str
) -> PermissionRequirement:
    return PermissionRequirement(
        object=ServicePermissionObject(
            instance_id=ctx.instance_id,
            owner=IMProfileOwner(
                scope=OwnerScopeKind.INSTANCE, owner_id=INSTANCE_OWNER_ID
            ),
            service_identity=identity,
            endpoint_identity=endpoint,
        ),
        level=PermissionLevel.READ,
    )


def endpoint_requirement(ctx: StepKernelCtx, url: str) -> PermissionRequirement:
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError(
            "External Plugin source URLs cannot contain credentials or fragments"
        )
    return network_endpoint_requirement(
        http_destination(url),
        instance_id=ctx.instance_id,
        namespace=NetworkNamespace.HOST,
        level=PermissionLevel.READ,
    )


def validated_query(query: str | None) -> str | None:
    if query is not None and len(query) > 80:
        raise ValueError("External Plugin search query exceeds its declared limit")
    return None if query is None else query.strip()


async def prepare_host_access(
    ctx: StepKernelCtx,
    path: str,
    *,
    access: FileAccess,
    extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
) -> tuple[FilesystemTargetPort, PermissionRequirement, FilesystemRefusalAliases]:
    target = await ctx.prepare_host_resource_target(
        path, required_access=access, extent=extent
    )
    try:
        admission = await ctx.admit_filesystem(
            target, required_access=access, extent=extent
        )
        return (
            target,
            admission.requirement,
            ((admission.requirement, admission.refusal_aliases),),
        )
    except BaseException:
        target.close()
        raise


def web_link(value: object) -> str | None:
    """A displayable http(s) link from untrusted metadata, or None."""

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 500 or any(character.isspace() for character in text):
        return None
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return text
