"""Acquire dotenv metadata first and capture only under the current file policy."""

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.context import (
    ExecutionFileAdmission,
    FilesystemCreationPort,
    FilesystemTargetPort,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    PermissionRequirement,
)


@dataclass(frozen=True)
class _DotenvSource:
    target: FilesystemTargetPort | None
    missing: FilesystemCreationPort | None

    def require_current(self) -> None:
        entry = self.target if self.target is not None else self.missing
        if entry is not None:
            entry.observe_route()

    def capture(self, route: VerifiedRoute | None) -> str | None:
        if self.target is None or route is None:
            return None
        with self.target.borrow_descriptor(route) as descriptor:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
        return self.target.read_bytes(route, limit=sys.maxsize).decode("utf-8")

    def close(self) -> None:
        if self.target is not None:
            self.target.close()
        if self.missing is not None:
            self.missing.close()


@dataclass(frozen=True)
class PreparedTaskEnvironment:
    sources: tuple[_DotenvSource, _DotenvSource]
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases

    def require_current(self) -> None:
        for source in self.sources:
            source.require_current()

    async def capture(
        self,
        ctx: ExecutionFileAdmission,
        *,
        requirements: tuple[PermissionRequirement, ...] = (),
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> CapturedTaskDotenv:
        aliases = {}
        for requirement, values in (*self.refusal_aliases, *refusal_aliases):
            aliases[requirement] = tuple(
                dict.fromkeys((*aliases.get(requirement, ()), *values))
            )
        present = tuple(
            source.target for source in self.sources if source.target is not None
        )
        absent = tuple(
            source.missing for source in self.sources if source.missing is not None
        )
        async with ctx.authorized_execution_routes(
            tuple(dict.fromkeys((*self.requirements, *requirements))),
            ownership=tuple(dict.fromkeys((*self.ownership, *ownership))),
            refusal_aliases=tuple(aliases.items()),
            verify=absent,
            read=present,
        ) as (_plan, routes):
            granted = iter(routes)
            texts = [
                source.capture(next(granted) if source.target is not None else None)
                for source in self.sources
            ]
            return CapturedTaskDotenv(job_text=texts[0], task_text=texts[1])

    def close(self) -> None:
        for source in self.sources:
            source.close()


async def prepare_task_environment(
    ctx: ExecutionFileAdmission, *, workdir: Path, shared_dir: Path | None
) -> PreparedTaskEnvironment:
    sources: list[_DotenvSource] = []
    requirements: list[PermissionRequirement] = []
    aliases: list[
        tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]]
    ] = []
    try:
        for directory in (shared_dir, workdir):
            if directory is None:
                sources.append(_DotenvSource(None, None))
                continue
            path = str(directory / ".env")
            try:
                target = await ctx.prepare_file_service_target(
                    path, required_access=FileAccess.READ_ONLY
                )
            except FileNotFoundError:
                missing = await ctx.prepare_file_service_creation(
                    path, required_access=FileAccess.READ_ONLY
                )
                source = _DotenvSource(None, missing)
                entry = missing
            else:
                source = _DotenvSource(target, None)
                entry = target
            sources.append(source)
            admission = await ctx.admit_filesystem(
                entry, required_access=FileAccess.READ_ONLY
            )
            requirements.append(admission.requirement)
            aliases.append((admission.requirement, admission.refusal_aliases))
        return PreparedTaskEnvironment(
            sources=(sources[0], sources[1]),
            requirements=tuple(dict.fromkeys(requirements)),
            ownership=ctx.filesystem_ownership,
            refusal_aliases=tuple(dict.fromkeys(aliases)),
        )
    except BaseException:
        for source in sources:
            source.close()
        raise
