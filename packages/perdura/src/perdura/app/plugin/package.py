"""Plugin package application authority."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonObject
from perdura.abi.plugin.filesystem import PluginFilesystemPlaneSpec
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import McpServerDeclaration
from perdura.abi.plugin.skill_declaration import PluginSkillDeclaration
from perdura.app.application_boundary import BoundaryError
from perdura.app.plugin_host.validation.model import Violation
from perdura.app.plugin_scaffold import PluginScaffold
from perdura.contracts.dashboard.plugins import PluginAssetContent
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion
from pydantic import BaseModel, ConfigDict
from returns.result import Result


class PortablePluginPackage(Protocol):
    @property
    def manifest(self) -> PluginManifest: ...

    @property
    def content(self) -> bytes: ...

    @property
    def content_digest(self) -> PluginContentDigest: ...

    @property
    def admission_warnings(self) -> tuple[Violation, ...]: ...


class ManifestPluginPackage(Protocol):
    @property
    def manifest(self) -> PluginManifest: ...


class CapturedPluginPackage(BaseModel):
    """The exact portable artifact admitted after its source was authorized."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: PluginManifest
    content: bytes
    content_digest: PluginContentDigest
    admission_warnings: tuple[Violation, ...]


class PluginArchiveFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    content: bytes


class PluginArchiveWrite(BaseModel):
    """Finite output names and bytes; preparing this intent performs no writes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    destination: str
    directory: bool
    name: PluginName
    version: PluginVersion
    files: tuple[PluginArchiveFile, ...]
    content_digest: PluginContentDigest | None = None
    components: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapturedPluginSource:
    """Canonical immutable bytes and the File reads that acquired them."""

    package: CapturedPluginPackage
    requirements: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases


class PluginPackageArchive(Protocol):
    def capture_agent_members(
        self, *, root: Path, members: Mapping[str, bytes]
    ) -> CapturedPluginPackage: ...

    async def prepare_agent_write(
        self, *, ctx: StepKernelCtx, intent: PluginArchiveWrite
    ) -> PreparedEffectPort: ...

    def package_files(
        self, package: PortablePluginPackage
    ) -> tuple[PluginArchiveFile, ...]: ...

    async def capture_agent_source(
        self, *, ctx: StepKernelCtx, path: str, draft_only: bool = False
    ) -> CapturedPluginSource: ...

    async def capture_agent_host_source(
        self, *, ctx: StepKernelCtx, path: str
    ) -> CapturedPluginSource: ...

    def build(self, root: Path) -> PortablePluginPackage: ...

    def read(self, path: Path) -> PortablePluginPackage: ...

    def read_content(
        self,
        content: bytes,
    ) -> Result[PortablePluginPackage, BoundaryError]: ...

    def discover_skills(
        self,
        package: PortablePluginPackage,
    ) -> tuple[PluginSkillDeclaration, ...]: ...

    def discover_skill_filesystem(
        self,
        package: PortablePluginPackage,
    ) -> tuple[PluginFilesystemPlaneSpec, ...]: ...

    def discover_mcp_servers(
        self,
        package: PortablePluginPackage,
    ) -> tuple[McpServerDeclaration, ...]: ...

    def write(
        self,
        package: PortablePluginPackage,
        *,
        package_root: Path,
    ) -> Path: ...

    def package_filename(
        self,
        *,
        name: PluginName,
        version: PluginVersion,
    ) -> str: ...

    def checkout(
        self,
        *,
        package: PortablePluginPackage,
        private_root: Path,
    ) -> JsonObject: ...

    def initialize(
        self,
        *,
        private_root: Path,
        scaffold: PluginScaffold,
    ) -> JsonObject: ...

    def build_task_draft(
        self,
        *,
        filesystem_projection: ContextFilesystemProjection,
        raw_path: str,
    ) -> PortablePluginPackage: ...

    def write_task_package(
        self,
        package: PortablePluginPackage,
        *,
        private_root: Path,
    ) -> str: ...

    def read_task_install_source(
        self,
        *,
        filesystem_projection: ContextFilesystemProjection,
        raw_path: str,
    ) -> PortablePluginPackage: ...

    def validate_source(
        self,
        package: PortablePluginPackage,
        *,
        available_plugins: frozenset[tuple[PluginName, PluginVersion]],
        workspace_authored: bool = False,
        run_package_code: bool = True,
    ) -> tuple[Violation, ...]: ...

    def read_dashboard_asset(
        self,
        *,
        root: Path,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]: ...

    def read_package_asset(
        self,
        *,
        root: Path,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]: ...

    def list_members(self, *, root: Path) -> tuple[PluginPackageMember, ...]: ...


class PluginPackageMember(Protocol):
    """One file the package contains, as decided by the archive authority."""

    @property
    def path(self) -> str: ...

    @property
    def size(self) -> int: ...


class PluginDependencyValidator(Protocol):
    def __call__(
        self,
        manifest: PluginManifest,
        available: frozenset[tuple[PluginName, PluginVersion]],
    ) -> tuple[Violation, ...]: ...
