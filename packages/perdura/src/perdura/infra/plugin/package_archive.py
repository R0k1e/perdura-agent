"""Canonical portable Plugin package archive authority."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from hashlib import sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import NewType, Protocol
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

import yaml
from packaging.version import InvalidVersion, Version
from perdura.abi import __abi__ as ABI_VERSION
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.declarations import PluginUiSurfaceDeclaration
from perdura.abi.plugin.filesystem import (
    ArtifactCopyScope,
    PluginFilesystemPlaneSpec,
)
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import (
    McpServerDeclaration,
    parse_codex_app_declarations,
    parse_mcp_server_declarations,
)
from perdura.abi.plugin.skill_declaration import PluginSkillDeclaration
from perdura.abi.plugin.ui import (
    APP_PAGE_MAX_FILE_BYTES,
    APP_PAGE_MAX_TOTAL_BYTES,
    APP_PAGE_TEXT_SUFFIXES,
)
from perdura.abi.tool.handle import handle_tool_result_name_for_spec
from perdura.app.application_boundary import (
    BoundaryError,
    BoundaryProblem,
    NotFoundBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.plugin.package import (
    CanonicalPluginPackage,
    CapturedPluginSource,
    PluginArchiveFile,
    PluginArchiveWrite,
    PortablePluginPackage,
)
from perdura.app.plugin_host.operation_names import operations_taken_from_perdura
from perdura.app.plugin_host.validation.model import (
    PluginAppProfileRefused,
    PluginValidationResult,
    Remediation,
    RuleId,
    RuleSeverity,
    Violation,
)
from perdura.contracts.dashboard.plugins import PluginAssetContent
from perdura.infra.persistence.fs.path_guard import (
    resolve_confined_dashboard_asset,
    resolve_confined_plugin_asset,
)
from perdura.infra.plugin.draft import (
    prepare_plugin_archive_write,
)
from perdura.infra.plugin.validation_rules import (
    check_plugin_dependencies,
    check_python_dependencies,
)
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.kernel.context.definitions import AGENT_INPUT_NAMES
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from perdura.primitive.json import canonical_json, load_json
from pydantic import BaseModel, ConfigDict
from returns.result import Failure, Result, Success

MANIFEST_PATH = "plugin.json"
_LEGACY_MANIFEST_PATH = "perdura-plugin.yml"
_CLAUDE_MANIFEST_PATH = ".claude-plugin/plugin.json"
_CODEX_MANIFEST_PATH = ".codex-plugin/plugin.json"
_CLAUDE_MCP_PATH = ".mcp.json"
_CODEX_MCP_PATH = ".codex-mcp.json"
_CODEX_APP_PATH = ".app.json"
ENTRYPOINT_PATH = "dev.perdura/plugin.py"
SKILL_PATH = "SKILL.md"
MCP_PATH = "mcp.json"
SKILL_REFERENCES_DIR = "references"
SKILL_SCRIPTS_DIR = "scripts"
SKILL_ASSETS_DIR = "assets"
_SKILL_PLANE_DIRS = (
    SKILL_REFERENCES_DIR,
    SKILL_SCRIPTS_DIR,
    SKILL_ASSETS_DIR,
)
_CANONICAL_FILE_MODE = stat.S_IFREG | 0o644
_CANONICAL_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_EXCLUDED_PARTS = frozenset({".git", "__pycache__"})
_MAX_ARCHIVE_BYTES = 80 * 1024 * 1024
_MAX_ENTRY_COUNT = 4096
_MAX_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_MEMBER_BYTES = 64 * 1024 * 1024
_SourceTreeFingerprint = NewType("_SourceTreeFingerprint", str)
_AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
# Named location for bytes that arrived over a request rather than from a path.
_UPLOADED_PACKAGE_LOCATION = Path("<uploaded>")
# Named location for bytes a binding already vouched for by digest.
_RESOURCE_PACKAGE_LOCATION = Path("<resource-package>")
# Any package the archive limits admit fits after its first read, so a read is
# never made slow by a working set the Builtin snapshot alone (2 MB) fits into.
_MAX_RETAINED_CONTENT_BYTES = 2 * _MAX_TOTAL_MEMBER_BYTES


class CanonicalPackageMember(BaseModel):
    """One file belonging to a package, by the canonical membership rule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    size: int


class PluginSkillDiscovery(BaseModel):
    """The immutable result of discovering one package's Agent Skills."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    declarations: tuple[PluginSkillDeclaration, ...] = ()
    filesystem: tuple[PluginFilesystemPlaneSpec, ...] = ()


class PluginMcpDiscovery(BaseModel):
    """The immutable result of discovering one package's MCP component."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    declarations: tuple[McpServerDeclaration, ...] = ()


class PluginPackageContents:
    """The members and declarations of one package digest.

    A digest names exactly one byte string, so everything here is a pure
    function of the bytes the caller's digest was confirmed against: the
    members, the Skills they declare, and the MCP servers they declare. One
    value is shared by every caller of that digest, so nothing it exposes can
    be replaced: the members are immutable bytes behind a read-only mapping,
    the entries are a tuple, and both discoveries are frozen values. That is
    also why this is a read-only object rather than a validated model -- it is
    never parsed from an external payload, only derived from bytes this module
    has just verified, and it must own a lock and its derived-once state.

    The canonical manifest and the two discoveries are derived on first
    request and kept; one that raises is not kept, so it raises again, with
    the same message, for the next caller that asks.
    """

    __slots__ = (
        "_canonical_manifest",
        "_digest",
        "_entries",
        "_mcp_servers",
        "_members",
        "_memo_lock",
        "_skills",
    )

    def __init__(
        self,
        *,
        digest: PluginContentDigest,
        entries: tuple[tuple[str, bytes], ...],
    ) -> None:
        self._digest = digest
        self._entries = entries
        self._members: Mapping[str, bytes] = MappingProxyType(dict(entries))
        self._memo_lock = threading.Lock()
        self._canonical_manifest: PluginManifest | None = None
        self._skills: PluginSkillDiscovery | None = None
        self._mcp_servers: PluginMcpDiscovery | None = None

    @property
    def digest(self) -> PluginContentDigest:
        """The digest these members were derived under."""

        return self._digest

    @property
    def entries(self) -> tuple[tuple[str, bytes], ...]:
        """The members as sorted (path, bytes) pairs."""

        return self._entries

    @property
    def members(self) -> Mapping[str, bytes]:
        """The members by package-relative path, read-only for every caller."""

        return self._members

    def member(self, member: str) -> bytes:
        """Read one safe member, refusing an unsafe path and an absent one."""

        relative = PurePosixPath(member)
        if (
            not member
            or relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise ValueError(
                "Plugin package member must be one safe package-relative path; "
                f"member={member!r}"
            )
        selected = self._members.get(relative.as_posix())
        if selected is None:
            raise ValueError(
                "Plugin package member is absent; "
                f"member={member!r} digest={self._digest!r}"
            )
        return selected

    def canonical_manifest(self) -> PluginManifest:
        """Project the manifest only when these members need canonical execution."""

        remembered = self._canonical_manifest
        if remembered is not None:
            return remembered
        classified, _ = _classified_entries(
            dict(self._entries), location=_RESOURCE_PACKAGE_LOCATION
        )
        if classified != self._members:
            raise ValueError(
                "Plugin package canonical manifest read requires canonical manifest bytes; "
                f"digest={self._digest!r}"
            )
        manifest = _parse_manifest(
            classified[MANIFEST_PATH], location=_RESOURCE_PACKAGE_LOCATION
        )
        with self._memo_lock:
            if self._canonical_manifest is None:
                self._canonical_manifest = manifest
            return self._canonical_manifest

    def skills(self) -> PluginSkillDiscovery:
        """The Agent Skills these members declare."""

        remembered = self._skills
        if remembered is not None:
            return remembered
        discovered = discover_plugin_skills(self._members)
        with self._memo_lock:
            if self._skills is None:
                self._skills = discovered
            return self._skills

    def mcp_servers(self) -> PluginMcpDiscovery:
        """The MCP servers these members declare."""

        remembered = self._mcp_servers
        if remembered is not None:
            return remembered
        discovered = discover_plugin_mcp_servers(self._members)
        with self._memo_lock:
            if self._mcp_servers is None:
                self._mcp_servers = discovered
            return self._mcp_servers


def _retained_content_bytes(contents: PluginPackageContents) -> int:
    return sum(len(member) for _, member in contents.entries)


def _derive_plugin_package_contents(
    content: bytes,
    *,
    digest: PluginContentDigest,
) -> PluginPackageContents:
    entries = _archive_entries(content, location=_RESOURCE_PACKAGE_LOCATION)
    _require_fixed_entries(entries, location=_RESOURCE_PACKAGE_LOCATION)
    if _canonical_zip(entries) != content:
        raise ValueError(
            "Plugin package member read requires canonical ZIP bytes; "
            f"digest={digest!r}"
        )
    return PluginPackageContents(digest=digest, entries=tuple(sorted(entries.items())))


class PluginPackageContentsCache:
    """Derive one digest's contents once, within a bound on retained bytes.

    The presented bytes are hashed on every read, whatever the cache holds, so
    the key is always a digest this call has just confirmed and bytes that are
    not the package they claim are refused here exactly as they were refused
    before anything was kept. Only a successful derivation is kept.

    There is no invalidation: a digest names one byte string, so a digest that
    resolves again resolves to the same bytes. The lock covers dictionary reads
    and updates alone -- hashing, parsing and discovery run outside it -- so two
    callers that miss one digest at once may both derive it, and exactly one
    result is kept and answered to both.
    """

    def __init__(self, *, max_retained_bytes: int) -> None:
        if max_retained_bytes <= 0:
            raise ValueError(
                "PluginPackageContentsCache requires a positive byte bound; "
                f"max_retained_bytes={max_retained_bytes}"
            )
        self._max_retained_bytes = max_retained_bytes
        self._lock = threading.Lock()
        self._retained: OrderedDict[PluginContentDigest, PluginPackageContents] = (
            OrderedDict()
        )
        self._retained_bytes = 0

    def read(
        self,
        content: bytes,
        *,
        expected_digest: PluginContentDigest,
    ) -> PluginPackageContents:
        actual_digest = PluginContentDigest(sha256(content).hexdigest())
        if actual_digest != expected_digest:
            raise ValueError(
                "Plugin package member read digest mismatch; "
                f"expected={expected_digest!r} actual={actual_digest!r}"
            )
        remembered = self._remembered(actual_digest)
        if remembered is not None:
            return remembered
        return self._retain(
            _derive_plugin_package_contents(content, digest=actual_digest)
        )

    def _remembered(
        self,
        digest: PluginContentDigest,
    ) -> PluginPackageContents | None:
        with self._lock:
            remembered = self._retained.get(digest)
            if remembered is not None:
                self._retained.move_to_end(digest)
            return remembered

    def _retain(self, contents: PluginPackageContents) -> PluginPackageContents:
        with self._lock:
            remembered = self._retained.get(contents.digest)
            if remembered is not None:
                self._retained.move_to_end(contents.digest)
                return remembered
            self._retained[contents.digest] = contents
            self._retained_bytes += _retained_content_bytes(contents)
            # The digest just read is kept whatever the bound says, so a bound
            # smaller than one package degrades to deriving every read rather
            # than to answering nothing.
            while (
                self._retained_bytes > self._max_retained_bytes
                and len(self._retained) > 1
            ):
                _, dropped = self._retained.popitem(last=False)
                self._retained_bytes -= _retained_content_bytes(dropped)
            return contents


_plugin_package_contents = PluginPackageContentsCache(
    max_retained_bytes=_MAX_RETAINED_CONTENT_BYTES,
)


def read_plugin_package_contents(
    content: bytes,
    *,
    expected_digest: PluginContentDigest,
) -> PluginPackageContents:
    """Answer the members and declarations of one already-claimed digest.

    The one owner for every caller that holds package bytes and the digest a
    binding, a registration or a materialization claims for them. It proves the
    bytes are that digest on every call, and derives what they contain once per
    digest for the life of the process.

    It is not an admission boundary: bytes nobody has vouched for become a
    digest in `canonical_plugin_package_from_content` and its siblings, which
    normalize foreign layouts and stay outside this path.
    """

    return _plugin_package_contents.read(content, expected_digest=expected_digest)


class PluginDeclarationValidator(Protocol):
    """Produce the package digest's declaration shape independently of its users."""

    def __call__(
        self,
        plugin_dir: Path,
        manifest: PluginManifest,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult: ...


class CanonicalPluginArchiveAdapter:
    """Concrete filesystem owner implementing the Application package archive port."""

    def __init__(
        self,
        scratch: ProcessScratch,
        *,
        validate_declarations: PluginDeclarationValidator | None = None,
    ) -> None:
        self._scratch = scratch
        self._validate_declarations = validate_declarations

    def build(self, root: Path) -> CanonicalPluginPackage:
        return build_canonical_source_package(root)

    def read(self, path: Path) -> CanonicalPluginPackage:
        return read_canonical_plugin_package(path)

    def capture_agent_members(
        self, *, root: Path, members: Mapping[str, bytes]
    ) -> CanonicalPluginPackage:
        """Classify authorized in-memory source bytes without touching a path."""
        return _build_canonical_plugin_package_from_entries(
            _validated_source_members(root, members), location=root
        )

    async def prepare_agent_write(
        self, *, ctx: StepKernelCtx, intent: PluginArchiveWrite
    ) -> PreparedEffectPort:
        return await prepare_plugin_archive_write(ctx=ctx, intent=intent)

    def package_files(
        self, package: PortablePluginPackage
    ) -> tuple[PluginArchiveFile, ...]:
        contents = read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        )
        return tuple(
            PluginArchiveFile(path=path, content=content)
            for path, content in contents.entries
        )

    async def capture_agent_source(
        self, *, ctx: StepKernelCtx, path: str, draft_only: bool = False
    ) -> CapturedPluginSource:
        return await self._capture_agent_source(
            ctx=ctx, path=path, draft_only=draft_only, host=False
        )

    async def capture_agent_host_source(
        self, *, ctx: StepKernelCtx, path: str
    ) -> CapturedPluginSource:
        """Explicit Host service acquisition, never a failed native fallback."""
        return await self._capture_agent_source(
            ctx=ctx, path=path, draft_only=False, host=True
        )

    async def _capture_agent_source(
        self, *, ctx: StepKernelCtx, path: str, draft_only: bool, host: bool
    ) -> CapturedPluginSource:
        """Acquire every package byte through the current held File authority.

        No archive build may reopen an Agent path after authorization. The
        resulting package is the same canonical classifier's immutable output.
        """
        requirements: list[PermissionRequirement] = []
        aliases: dict[
            PermissionRequirement, tuple[FilesystemPermissionObject, ...]
        ] = {}

        def retain_aliases(
            requirement: PermissionRequirement,
            targets: tuple[FilesystemPermissionObject, ...],
        ) -> None:
            aliases[requirement] = tuple(
                dict.fromkeys((*aliases.get(requirement, ()), *targets))
            )

        entries: dict[str, bytes] = {}
        total = 0
        root_path: Path | None = None

        async def capture(
            raw_path: str, relative: tuple[str, ...], ancestors: frozenset[Path]
        ) -> bytes | None:
            nonlocal total, root_path
            target = (
                await ctx.prepare_host_resource_target(
                    raw_path, required_access=FileAccess.READ_ONLY
                )
                if host
                else ctx.prepare_filesystem_target(raw_path)
            )
            try:
                canonical = Path(target.canonical_path)
                if root_path is None:
                    root_path = canonical
                elif not canonical.is_relative_to(root_path):
                    raise ValueError(
                        "Plugin package membership rejects symlinks escaping the root"
                    )
                admission = await ctx.admit_filesystem(
                    target, required_access=FileAccess.READ_ONLY
                )
                requirement = admission.requirement
                await ctx.require_permissions(
                    (requirement,),
                    ownership=ctx.filesystem_ownership,
                    refusal_aliases=((requirement, admission.refusal_aliases),),
                )
                async with ctx.admit_filesystem_route(
                    target, required_access=FileAccess.READ_ONLY
                ) as route:
                    with target.borrow_descriptor(route) as descriptor:
                        metadata = os.fstat(descriptor)
                    requirements.append(requirement)
                    retain_aliases(requirement, admission.refusal_aliases)
                    if stat.S_ISDIR(metadata.st_mode):
                        if canonical in ancestors:
                            raise ValueError(
                                "Plugin package membership rejects a symlink directory cycle"
                            )
                    elif stat.S_ISREG(metadata.st_mode):
                        if draft_only and not relative:
                            raise ValueError(
                                "Plugin draft path must be an existing directory"
                            )
                        content = target.read_bytes(
                            route,
                            limit=_MAX_ARCHIVE_BYTES
                            if not relative
                            else _MAX_MEMBER_BYTES,
                        )
                        if not relative:
                            if canonical.suffix != ".zip":
                                raise ValueError(
                                    "Plugin install source must be a source directory or .zip file"
                                )
                            return content
                        if len(entries) >= _MAX_ENTRY_COUNT:
                            raise ValueError(
                                "Plugin package exceeds package member limit"
                            )
                        total += len(content)
                        if total > _MAX_TOTAL_MEMBER_BYTES:
                            raise ValueError(
                                "Plugin package exceeds total member size limit"
                            )
                        entries[PurePosixPath(*relative).as_posix()] = content
                        return None
                    else:
                        raise ValueError(
                            "Plugin package membership requires regular files and directories"
                        )
                directory_admission = await ctx.admit_filesystem(
                    target,
                    required_access=FileAccess.READ_ONLY,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
                directory_requirement = directory_admission.requirement
                directory_aliases = directory_admission.refusal_aliases
                await ctx.require_permissions(
                    (directory_requirement,),
                    ownership=ctx.filesystem_ownership,
                    refusal_aliases=((directory_requirement, directory_aliases),),
                )
                async with ctx.admit_filesystem_route(
                    target,
                    required_access=FileAccess.READ_ONLY,
                    extent=FilesystemObjectExtent.DIRECTORY,
                ) as directory_route:
                    with target.open_descriptor(
                        directory_route, os.O_RDONLY | os.O_DIRECTORY
                    ) as descriptor:
                        names = tuple(sorted(os.listdir(descriptor)))
                requirements.append(directory_requirement)
                retain_aliases(directory_requirement, directory_aliases)
                for name in names:
                    if name in _EXCLUDED_PARTS:
                        continue
                    await capture(
                        str(canonical / name),
                        (*relative, name),
                        ancestors | {canonical},
                    )
                return None
            finally:
                target.close()

        archive = await capture(path, (), frozenset())
        package = (
            _build_canonical_plugin_package_from_entries(entries, location=Path(path))
            if archive is None
            else canonical_plugin_package_from_content(archive, location=Path(path))
        )
        return CapturedPluginSource(
            package=package,
            requirements=tuple(dict.fromkeys(requirements)),
            refusal_aliases=tuple(aliases.items()),
        )

    def read_content(
        self,
        content: bytes,
    ) -> Result[CanonicalPluginPackage, BoundaryError]:
        """Parse package bytes that never existed as a file on this Host.

        Every archive rule -- the size limit, the entry limits, path safety and
        the canonical-encoding equality -- is the one already stated by
        `canonical_plugin_package_from_content`; this only normalizes its
        refusal for a caller that has no exception boundary of its own.
        """
        try:
            return Success(
                canonical_plugin_package_from_content(
                    content,
                    location=_UPLOADED_PACKAGE_LOCATION,
                )
            )
        except ValueError as error:
            return Failure(
                ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
            )

    def discover_skills(
        self,
        package: PortablePluginPackage,
    ) -> tuple[PluginSkillDeclaration, ...]:
        return (
            read_plugin_package_contents(
                package.content,
                expected_digest=package.content_digest,
            )
            .skills()
            .declarations
        )

    def discover_skill_filesystem(
        self,
        package: PortablePluginPackage,
    ) -> tuple[PluginFilesystemPlaneSpec, ...]:
        return (
            read_plugin_package_contents(
                package.content,
                expected_digest=package.content_digest,
            )
            .skills()
            .filesystem
        )

    def discover_mcp_servers(
        self,
        package: PortablePluginPackage,
    ) -> tuple[McpServerDeclaration, ...]:
        return (
            read_plugin_package_contents(
                package.content,
                expected_digest=package.content_digest,
            )
            .mcp_servers()
            .declarations
        )

    def package_filename(
        self,
        *,
        name: PluginName,
        version: PluginVersion,
    ) -> str:
        return canonical_plugin_package_filename(name=name, version=version)

    def validate_source(
        self,
        package: PortablePluginPackage,
        *,
        available_plugins: frozenset[tuple[PluginName, PluginVersion]],
        hooked_names: frozenset[str],
        operations_of_perdura: frozenset[str],
        workspace_authored: bool = False,
        run_package_code: bool = True,
    ) -> tuple[Violation, ...]:
        validator = self._validate_declarations
        if validator is None:
            raise RuntimeError(
                "Package archive admission requires a declaration validator"
            )
        return validate_plugin_source(
            package,
            available_plugins=available_plugins,
            hooked_names=hooked_names,
            operations_of_perdura=operations_of_perdura,
            scratch=self._scratch,
            validate_declarations=validator,
            workspace_authored=workspace_authored,
            run_package_code=run_package_code,
        )

    def read_dashboard_asset(
        self,
        *,
        root: Path,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]:
        return resolve_confined_dashboard_asset(root, file_path)

    def read_package_asset(
        self,
        *,
        root: Path,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]:
        """Read one file anywhere in a package, confined to its own root.

        Unlike `read_dashboard_asset`, this carries no `dashboard/`-prefix
        restriction: it backs the Dashboard Plugin detail page's Skill-folder
        file view, whose members live wherever the manifest's Skill entrypoint
        does. Reading anything the exported package archive already exposes in
        full is not a broader disclosure than that existing export.

        Root confinement alone is not enough, because it would also serve
        interpreter build products that are not package members at all. The
        readable set and the listed set are one set.
        """
        members = {member.path for member in canonical_source_members(root)}
        if file_path not in members:
            return Failure(
                NotFoundBoundaryError(
                    problem=BoundaryProblem(message="Asset not found")
                )
            )
        return resolve_confined_plugin_asset(root, file_path)

    def list_members(self, *, root: Path) -> tuple[CanonicalPackageMember, ...]:
        return canonical_source_members(root)


def _canonical_package(package: PortablePluginPackage) -> CanonicalPluginPackage:
    if isinstance(package, CanonicalPluginPackage):
        return package
    return CanonicalPluginPackage(
        manifest=package.manifest,
        content=package.content,
        content_digest=package.content_digest,
        admission_warnings=(),
    )


def build_canonical_plugin_package(root: Path) -> CanonicalPluginPackage:
    """Validate one source directory and create byte-stable portable ZIP bytes."""

    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(
            "build_canonical_plugin_package requires an existing directory; "
            f"root={resolved_root!s}"
        )
    source_entries = _source_entries(resolved_root)
    return _build_canonical_plugin_package_from_entries(
        source_entries,
        location=resolved_root,
    )


def _build_canonical_plugin_package_from_entries(
    source_entries: dict[str, bytes],
    *,
    location: Path,
) -> CanonicalPluginPackage:
    classified_entries, admission_warnings = _classified_entries(
        source_entries,
        location=location,
    )
    manifest = _parse_manifest(
        classified_entries[MANIFEST_PATH],
        location=location,
    )
    content = _canonical_zip(classified_entries)
    return CanonicalPluginPackage(
        manifest=manifest,
        content=content,
        content_digest=PluginContentDigest(sha256(content).hexdigest()),
        admission_warnings=admission_warnings,
    )


_source_package_cache: dict[
    Path, tuple[_SourceTreeFingerprint, CanonicalPluginPackage]
] = {}


def _source_fingerprint(
    source_entries: dict[str, bytes],
) -> _SourceTreeFingerprint:
    digest = sha256()
    for member, content in sorted(source_entries.items()):
        encoded_member = member.encode("utf-8")
        digest.update(len(encoded_member).to_bytes(8, byteorder="big"))
        digest.update(encoded_member)
        digest.update(len(content).to_bytes(8, byteorder="big"))
        digest.update(content)
    return _SourceTreeFingerprint(digest.hexdigest())


def build_canonical_source_package(root: Path) -> CanonicalPluginPackage:
    """Build a canonical package memoized by its exact source-entry snapshot."""

    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(
            "build_canonical_source_package requires an existing directory; "
            f"root={resolved_root!s}"
        )
    source_entries = _source_entries(resolved_root)
    return build_canonical_source_members(resolved_root, source_entries)


def build_canonical_source_members(
    root: Path, members: Mapping[str, bytes]
) -> CanonicalPluginPackage:
    """Canonicalize one captured source snapshot through the source fingerprint owner."""

    resolved_root = root.resolve()
    source_entries = _validated_source_members(root, members)
    fingerprint = _source_fingerprint(source_entries)
    cached = _source_package_cache.get(resolved_root)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    package = _build_canonical_plugin_package_from_entries(
        source_entries,
        location=resolved_root,
    )
    _source_package_cache[resolved_root] = (fingerprint, package)
    return package


def _validated_source_members(
    root: Path, members: Mapping[str, bytes]
) -> dict[str, bytes]:
    source_entries = dict(members)
    if len(source_entries) > _MAX_ENTRY_COUNT:
        raise ValueError(f"Plugin source snapshot exceeds member limit; root={root!s}")
    total_bytes = 0
    for member, content in source_entries.items():
        relative = PurePosixPath(member)
        if (
            not member
            or relative.is_absolute()
            or "\\" in member
            or any(part in {"", ".", ".."} for part in member.split("/"))
        ):
            raise ValueError(
                f"Plugin source snapshot has an unsafe member; member={member!r}"
            )
        if len(content) > _MAX_MEMBER_BYTES:
            raise ValueError(
                f"Plugin source snapshot exceeds member size; member={member!r}"
            )
        total_bytes += len(content)
    if total_bytes > _MAX_TOTAL_MEMBER_BYTES:
        raise ValueError(f"Plugin source snapshot exceeds total size; root={root!s}")
    return source_entries


def read_canonical_plugin_package(path: Path) -> CanonicalPluginPackage:
    """Validate one existing portable package and require canonical encoding."""

    resolved_path = path.resolve()
    if not resolved_path.is_file() or resolved_path.suffix.lower() != ".zip":
        raise ValueError(
            "read_canonical_plugin_package requires one regular ZIP file; "
            f"path={resolved_path!s}"
        )
    content = resolved_path.read_bytes()
    return canonical_plugin_package_from_content(content, location=resolved_path)


def canonical_plugin_package_from_content(
    content: bytes, *, location: Path
) -> CanonicalPluginPackage:
    """Normalize one safe ZIP input into a canonical Plugin package."""

    entries = _archive_entries(content, location=location)
    classified, admission_warnings = _classified_entries(entries, location=location)
    canonical = _canonical_zip(classified)
    if MANIFEST_PATH in entries and canonical != content:
        raise ValueError(
            "canonical_plugin_package_from_content requires canonical Perdura ZIP bytes; "
            f"location={location!s} actual_digest={sha256(content).hexdigest()} "
            f"canonical_digest={sha256(canonical).hexdigest()}"
        )
    manifest = _parse_manifest(classified[MANIFEST_PATH], location=location)
    return CanonicalPluginPackage(
        manifest=manifest,
        content=canonical,
        content_digest=PluginContentDigest(sha256(canonical).hexdigest()),
        admission_warnings=admission_warnings,
    )


def canonical_plugin_package_filename(
    *,
    name: PluginName,
    version: PluginVersion,
) -> str:
    """Name one canonical transport package.

    Single authority for the archive filename: every materialized package and
    every exported copy of the same identity must answer to the same name.
    """

    return f"{name}-{version}.zip"


def materialize_plugin_package_contents(
    contents: PluginPackageContents,
    *,
    target_root: Path,
) -> Path:
    """Extract verified package members into one fresh confined directory."""

    resolved_root = target_root.resolve()
    if resolved_root.exists():
        raise ValueError(
            "materialize_plugin_package_contents requires an absent target; "
            f"target_root={resolved_root!s}"
        )
    make_directories(resolved_root)
    for relative, content in contents.entries:
        target = resolved_root.joinpath(*PurePosixPath(relative).parts)
        if not target.is_relative_to(resolved_root):
            raise ValueError(
                "materialize_plugin_package_contents member escapes target; "
                f"target_root={resolved_root!s} member={relative!r}"
            )
        make_directories(target.parent)
        target.write_bytes(content)
    return resolved_root


def app_profile_declarations(
    contents: PluginPackageContents,
    *,
    workspace_authored: bool = False,
) -> PluginDeclarationDocument | None:
    """Check the exact package before consulting cached or executable declarations."""
    manifest = contents.canonical_manifest()
    extension = manifest.perdura_extension
    view = manifest.ui
    members = contents.members
    has_app_assets = any(
        member.startswith(("dashboard/", "commands/")) for member in members
    )
    host_code = (
        manifest.entrypoint is not None
        or bool(manifest.definitions)
        or any(member.startswith("dev.perdura/") for member in members)
    )
    if view is None and not has_app_assets:
        if workspace_authored and host_code:
            raise PluginAppProfileRefused("Workspace packages cannot supply Host code.")
        return None

    if (
        host_code
        or extension.core
        or extension.filesystem
        or extension.python_dependencies
        or extension.plugin_dependencies
        or extension.codex_apps
    ):
        raise PluginAppProfileRefused(
            "An App package cannot supply Host surfaces or dependencies."
        )
    if view is None:
        raise PluginAppProfileRefused("App assets require a UI declaration.")
    if view.command_app is None:
        if workspace_authored or view.ports:
            raise PluginAppProfileRefused(
                "Declare an App with command ports to use this UI."
            )
        if view.path not in members or any(
            member != MANIFEST_PATH and not member.startswith("dashboard/")
            for member in members
        ):
            raise PluginAppProfileRefused(
                "A static UI may carry only its dashboard assets."
            )
    else:
        page_files = set(view.command_app.page_files)
        scripts = {
            command.script for command in view.command_app.commands if command.script
        }
        if not (page_files | scripts).issubset(members) or any(
            member != MANIFEST_PATH
            and not member.startswith("commands/")
            and member not in page_files
            for member in members
        ):
            raise PluginAppProfileRefused(
                "An App may carry only its manifest, command files and declared page files."
            )
        page_sizes = [len(members[filename]) for filename in page_files]
        if (
            any(size > APP_PAGE_MAX_FILE_BYTES for size in page_sizes)
            or sum(page_sizes) > APP_PAGE_MAX_TOTAL_BYTES
        ):
            raise PluginAppProfileRefused("App page files exceed the byte limits.")
        for filename in page_files:
            if PurePosixPath(filename).suffix in APP_PAGE_TEXT_SUFFIXES:
                try:
                    members[filename].decode("utf-8")
                except UnicodeDecodeError as error:
                    raise PluginAppProfileRefused(
                        "App page text files must use UTF-8."
                    ) from error
    return PluginDeclarationDocument(
        content_digest=contents.digest, ui=(PluginUiSurfaceDeclaration(view=view),)
    )


def app_profile_violation(error: PluginAppProfileRefused) -> Violation:
    return Violation(
        severity=RuleSeverity.ERROR,
        rule_id=RuleId.APP_PROFILE,
        remediation=Remediation(
            problem=str(error),
            fix="Use a declarative App with command ports.",
            location=MANIFEST_PATH,
        ),
    )


def validate_plugin_source(
    package: PortablePluginPackage,
    *,
    available_plugins: frozenset[tuple[PluginName, PluginVersion]],
    hooked_names: frozenset[str],
    operations_of_perdura: frozenset[str],
    scratch: ProcessScratch,
    validate_declarations: PluginDeclarationValidator,
    workspace_authored: bool = False,
    run_package_code: bool = True,
) -> tuple[Violation, ...]:
    """Combine digest-owned declaration shape with current dependency checks.

    The package's canonical bytes are materialized into an ephemeral directory
    of this process's scratch lease (removed on return, and with the lease
    after any death) so the validator can locate its manifest and entrypoint
    module on disk. The declaration producer uses the admission child when a
    document is missing. Dependency availability is evaluated on every request,
    including a request that reuses the stored declaration document. Without
    `run_package_code` no child starts and only the manifest is checked.
    """
    canonical = _canonical_package(package)
    contents = read_plugin_package_contents(
        canonical.content,
        expected_digest=canonical.content_digest,
    )
    manifest = contents.canonical_manifest()
    try:
        app = app_profile_declarations(contents, workspace_authored=workspace_authored)
    except PluginAppProfileRefused as error:
        return (app_profile_violation(error),)
    if app is not None:
        return canonical.admission_warnings
    dependency_violations = (
        *check_python_dependencies(manifest),
        *check_plugin_dependencies(manifest, available_plugins),
    )
    if not run_package_code:
        return (*canonical.admission_warnings, *dependency_violations)
    with scratch.temporary_directory("plugin-validate-") as plugin_dir:
        for relative, content in contents.entries:
            target = plugin_dir.joinpath(*relative.split("/"))
            make_directories(target.parent)
            target.write_bytes(content)
        result = validate_declarations(
            plugin_dir,
            manifest,
            content_digest=canonical.content_digest,
        )
        if result.declarations is not None and result.declarations.ui:
            return (
                app_profile_violation(
                    PluginAppProfileRefused(
                        "App UI must come from the verified manifest."
                    )
                ),
            )
        return (
            *canonical.admission_warnings,
            *result.violations,
            *_operations_of_perdura(result.declarations, operations_of_perdura),
            *_guides_that_never_run(result.declarations),
            *_hooks_that_select_no_call(result.declarations, hooked_names),
            *dependency_violations,
        )


def _operations_of_perdura(
    document: PluginDeclarationDocument | None, names: frozenset[str]
) -> Iterator[Violation]:
    """Refuse each operation declared under a name of Perdura."""

    if document is None:
        return
    for problem in operations_taken_from_perdura(document, names):
        yield Violation(
            severity=RuleSeverity.ERROR,
            rule_id=RuleId.SURFACE_OPERATION_OF_PERDURA,
            remediation=Remediation(
                problem=problem,
                fix="Rename the operation and the kernel_ops of the Tools that call it",
                location="kernel_op_registrars",
            ),
        )


def _guides_that_never_run(
    document: PluginDeclarationDocument | None,
) -> Iterator[Violation]:
    """Name each guide whose Message no Agent is given; the package still loads."""

    for surface in () if document is None else document.message_guides:
        for guide in surface.contributions:
            if guide.target in AGENT_INPUT_NAMES:
                continue
            yield Violation(
                severity=RuleSeverity.WARNING,
                rule_id=RuleId.SURFACE_GUIDE_NEVER_RUNS,
                remediation=Remediation(
                    problem=(
                        f"message guide {guide.contributor_id!r} never runs: no "
                        f"Agent is given a Message named {str(guide.target)!r}"
                    ),
                    fix=(
                        "Put the advice into the result that the Tool or its "
                        "Handle returns, or into the description of the Tool, or "
                        f"target one of {sorted(map(str, AGENT_INPUT_NAMES))}"
                    ),
                    location=guide.contributor.as_string(),
                ),
            )


def _hooks_that_select_no_call(
    document: PluginDeclarationDocument | None, hooked_names: frozenset[str]
) -> Iterator[Violation]:
    """Name each hook that selects a name no Tool has; the package still loads."""

    if document is None:
        return
    own = {
        *(
            tool.contract.qualified_name
            for surface in document.tools
            for tool in surface.tools
        ),
        *(
            handle_tool_result_name_for_spec(handle.contract, method.name)
            for surface in document.tools
            for handle in surface.handles
            for method in handle.contract.methods
        ),
    }
    for surface in document.hooks:
        for hook in surface.hooks:
            for name in sorted(hook.tool_names - hooked_names - own):
                yield Violation(
                    severity=RuleSeverity.WARNING,
                    rule_id=RuleId.SURFACE_HOOK_SELECTS_NO_CALL,
                    remediation=Remediation(
                        problem=(
                            f"hook {hook.name!r} never runs for {name!r}: no Tool "
                            "has this name"
                        ),
                        fix="Select the name of a Tool, or no name for every Tool",
                        location=hook.factory.as_string(),
                    ),
                )


def _iter_source_members(root: Path) -> Iterator[tuple[str, Path]]:
    """Yield the files that belong to the package rooted at `root`, in order.

    Membership is decided here and nowhere else. Everything that answers "which
    files does this package contain" — the canonical archive, its digest, and the
    Dashboard's file listing — reads this one traversal, so a build product can
    never be a member of one answer and not the other.
    """

    resolved_root = root.resolve()

    def visit(
        directory: Path,
        relative_parts: tuple[str, ...],
        ancestors: frozenset[Path],
    ) -> Iterator[tuple[str, Path]]:
        try:
            resolved_directory = directory.resolve()
        except (OSError, RuntimeError) as error:
            raise ValueError(
                "Plugin package membership cannot resolve a source directory; "
                f"root={root!s} path={directory!s} reason={error}"
            ) from error
        if not resolved_directory.is_relative_to(resolved_root):
            raise ValueError(
                "Plugin package membership rejects symlinks escaping the root; "
                f"root={root!s} path={directory!s} target={resolved_directory!s}"
            )
        if resolved_directory in ancestors:
            raise ValueError(
                "Plugin package membership rejects a symlink directory cycle; "
                f"root={root!s} path={directory!s} target={resolved_directory!s}"
            )
        next_ancestors = ancestors | {resolved_directory}
        try:
            children = tuple(sorted(directory.iterdir(), key=lambda path: path.name))
        except OSError as error:
            raise ValueError(
                "Plugin package membership cannot read a source directory; "
                f"root={root!s} path={directory!s} reason={error}"
            ) from error
        for path in children:
            relative = PurePosixPath(*relative_parts, path.name)
            if any(part in _EXCLUDED_PARTS for part in relative.parts):
                continue
            if path.is_symlink():
                try:
                    resolved_target = path.resolve()
                except (OSError, RuntimeError) as error:
                    raise ValueError(
                        "Plugin package membership cannot resolve a source symlink; "
                        f"root={root!s} path={path!s} reason={error}"
                    ) from error
                if not resolved_target.is_relative_to(resolved_root):
                    raise ValueError(
                        "Plugin package membership rejects symlinks escaping the root; "
                        f"root={root!s} path={path!s} target={resolved_target!s}"
                    )
                if resolved_target.is_dir():
                    yield from visit(path, relative.parts, next_ancestors)
                    continue
                if not resolved_target.is_file():
                    raise ValueError(
                        "Plugin package membership accepts only existing file or "
                        "directory symlinks inside the root; "
                        f"root={root!s} path={path!s} target={resolved_target!s}"
                    )
                yield relative.as_posix(), resolved_target
                continue
            if path.is_dir():
                yield from visit(path, relative.parts, next_ancestors)
                continue
            if path.is_file():
                yield relative.as_posix(), path

    yield from visit(root, (), frozenset())


def canonical_source_members(root: Path) -> tuple[CanonicalPackageMember, ...]:
    """List package members with their sizes, without reading their bytes.

    The size projection of `_iter_source_members`. `_source_entries` is the byte
    projection of the same traversal; the two cannot disagree about membership.
    """

    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(
            "canonical_source_members requires an existing directory; "
            f"root={resolved_root!s}"
        )
    return tuple(
        CanonicalPackageMember(path=member, size=path.stat().st_size)
        for member, path in _iter_source_members(resolved_root)
    )


def _source_entries(root: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    total_bytes = 0
    for member, path in _iter_source_members(root):
        if len(entries) >= _MAX_ENTRY_COUNT:
            raise ValueError(
                "build_canonical_plugin_package exceeds package member limit; "
                f"root={root!s} limit={_MAX_ENTRY_COUNT}"
            )
        member_bytes = path.stat().st_size
        if member_bytes > _MAX_MEMBER_BYTES:
            raise ValueError(
                "build_canonical_plugin_package exceeds member size limit; "
                f"root={root!s} path={path!s} size={member_bytes} "
                f"limit={_MAX_MEMBER_BYTES}"
            )
        next_total_bytes = total_bytes + member_bytes
        if next_total_bytes > _MAX_TOTAL_MEMBER_BYTES:
            raise ValueError(
                "build_canonical_plugin_package exceeds total member size limit; "
                f"root={root!s} size={next_total_bytes} "
                f"limit={_MAX_TOTAL_MEMBER_BYTES}"
            )
        entries[member] = path.read_bytes()
        total_bytes = next_total_bytes
    return entries


def _classified_entries(
    source_entries: dict[str, bytes], *, location: Path
) -> tuple[dict[str, bytes], tuple[Violation, ...]]:
    source_markers = tuple(
        marker
        for marker in (
            MANIFEST_PATH,
            _CLAUDE_MANIFEST_PATH,
            _CODEX_MANIFEST_PATH,
        )
        if marker in source_entries
    )
    if len(source_markers) > 1:
        raise ValueError(
            "Plugin package source classifications are mutually exclusive; "
            f"location={location!s} manifests={source_markers!r}"
        )
    if MANIFEST_PATH in source_entries:
        if _LEGACY_MANIFEST_PATH in source_entries:
            raise ValueError(
                "Plugin package contains the deleted legacy manifest; "
                f"location={location!s} legacy={_LEGACY_MANIFEST_PATH!r} "
                f"required={MANIFEST_PATH!r}"
            )
        canonical_entries = dict(source_entries)
        document = _parse_manifest_document(
            source_entries[MANIFEST_PATH],
            location=location,
        )
        _manifest_from_document(document, location=location)
        canonical_entries[MANIFEST_PATH] = canonical_json(document).encode("utf-8")
        _require_fixed_entries(canonical_entries, location=location)
        return canonical_entries, _unknown_manifest_field_warnings(document)
    if _LEGACY_MANIFEST_PATH in source_entries:
        raise ValueError(
            "Plugin package requires the canonical JSON manifest; "
            f"location={location!s} legacy={_LEGACY_MANIFEST_PATH!r} "
            f"required={MANIFEST_PATH!r}"
        )
    if SKILL_PATH in source_entries:
        return _normalize_skill_entries(source_entries, location=location), ()
    if _CLAUDE_MANIFEST_PATH in source_entries:
        return _normalize_foreign_entries(
            source_entries,
            manifest_path=_CLAUDE_MANIFEST_PATH,
            vendor_namespace="com.anthropic.claude-code",
            location=location,
        )
    if _CODEX_MANIFEST_PATH in source_entries:
        return _normalize_foreign_entries(
            source_entries,
            manifest_path=_CODEX_MANIFEST_PATH,
            vendor_namespace="com.openai.codex",
            location=location,
        )
    raise ValueError(
        "build_canonical_plugin_package requires a Plugin manifest or root Skill; "
        f"location={location!s} manifest={MANIFEST_PATH!r} skill={SKILL_PATH!r}"
    )


_DROPPED_FOREIGN_PREFIXES = (
    "agents",
    "hooks",
    ".lsp.json",
    "monitors",
    "bin",
    "workflows",
    "output-styles",
    "themes",
    "settings.json",
)
_DROPPED_FOREIGN_MANIFEST_FIELDS = (
    "agents",
    "hooks",
    "lsp",
    "monitors",
    "bin",
    "workflows",
    "outputStyles",
    "themes",
    "settings",
    "channels",
    "apps",
)


def _normalize_foreign_entries(
    source_entries: dict[str, bytes],
    *,
    manifest_path: str,
    vendor_namespace: str,
    location: Path,
) -> tuple[dict[str, bytes], tuple[Violation, ...]]:
    manifest = _foreign_json_mapping(
        source_entries[manifest_path],
        location=location,
        member=manifest_path,
    )
    canonical_manifest = _foreign_manifest(
        manifest,
        vendor_namespace=vendor_namespace,
        location=location,
    )
    if vendor_namespace == "com.openai.codex" and _CODEX_APP_PATH in source_entries:
        _normalize_codex_app_manifest(
            canonical_manifest,
            source_entries[_CODEX_APP_PATH],
            location=location,
        )
    normalized = {
        member: content
        for member, content in source_entries.items()
        if not _foreign_member_is_removed(member)
    }
    normalized[MANIFEST_PATH] = _canonical_manifest_bytes(
        json.dumps(canonical_manifest, ensure_ascii=False).encode("utf-8"),
        location=location,
    )
    warnings: list[Violation] = []
    warnings.extend(
        _foreign_drop_warning(f"{manifest_path}:{field}")
        for field in _DROPPED_FOREIGN_MANIFEST_FIELDS
        if field in manifest
    )

    mcp_source = _foreign_mcp_source(
        source_entries,
        manifest,
        vendor_namespace=vendor_namespace,
        location=location,
    )
    if mcp_source is not None:
        mcp_entries, mcp_warnings = _normalize_foreign_mcp(
            mcp_source,
            location=location,
        )
        if mcp_entries:
            normalized[MCP_PATH] = _canonical_json_bytes({"mcpServers": mcp_entries})
        warnings.extend(mcp_warnings)

    if vendor_namespace == "com.anthropic.claude-code":
        for member, content in tuple(normalized.items()):
            parts = PurePosixPath(member).parts
            if len(parts) != 3 or parts[0] != "skills" or parts[2] != SKILL_PATH:
                continue
            normalized[member] = _normalize_foreign_skill_document(
                content,
                member=member,
                skill_name=parts[1],
                location=location,
            )
        command_entries = _normalize_claude_commands(
            source_entries,
            normalized,
            location=location,
        )
        normalized.update(command_entries)

    warnings.extend(
        _foreign_drop_warning(member)
        for member in sorted(source_entries)
        if _foreign_member_is_dropped(member)
    )
    _require_fixed_entries(normalized, location=location)
    return normalized, _deduplicate_warnings(warnings)


def _foreign_json_mapping(
    content: bytes,
    *,
    location: Path,
    member: str,
) -> dict[str, object]:
    try:
        raw: object = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as error:
        raise ValueError(
            "Foreign Plugin JSON must be UTF-8; "
            f"location={location!s} member={member!r} reason={error}"
        ) from error
    if not isinstance(raw, Mapping):
        raise ValueError(
            "Foreign Plugin JSON must be an object; "
            f"location={location!s} member={member!r} actual_type={type(raw).__name__}"
        )
    if any(not isinstance(key, str) for key in raw):
        raise ValueError(
            "Foreign Plugin JSON keys must be strings; "
            f"location={location!s} member={member!r}"
        )
    normalized: dict[str, object] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ValueError(
                "Foreign Plugin JSON keys must be strings; "
                f"location={location!s} member={member!r} key={key!r}"
            )
        normalized[key] = value
    return normalized


def _foreign_manifest(
    source: Mapping[str, object],
    *,
    vendor_namespace: str,
    location: Path,
) -> dict[str, object]:
    name = source.get("name")
    description = source.get("description")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(
            "Foreign Plugin manifest requires a non-empty name; "
            f"location={location!s} value={name!r}"
        )
    if not isinstance(description, str) or not description.strip():
        raise ValueError(
            "Foreign Plugin manifest requires a non-empty description; "
            f"location={location!s} value={description!r}"
        )
    version = source.get("version", "0.0.0")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(
            "Foreign Plugin manifest version must be text; "
            f"location={location!s} value={version!r}"
        )
    manifest: dict[str, object] = {
        "$schema": _AGENT_PLUGINS_SCHEMA,
        "name": name.strip(),
        "version": version.strip(),
        "description": description.strip(),
    }
    for field in ("author", "homepage", "repository", "license", "keywords"):
        if field not in source:
            continue
        value = source[field]
        if field == "author" and isinstance(value, str):
            value = {"name": value}
        manifest[field] = value

    extensions: dict[str, object] = {}
    existing_extensions = source.get("extensions")
    if isinstance(existing_extensions, Mapping):
        extensions.update(
            {str(key): value for key, value in existing_extensions.items()}
        )
    vendor_fields = (
        {"displayName", "defaultEnabled", "metadata", "experimental"}
        if vendor_namespace == "com.anthropic.claude-code"
        else {"interface"}
    )
    vendor_values = {
        field: source[field] for field in sorted(vendor_fields) if field in source
    }
    if vendor_values:
        extensions[vendor_namespace] = vendor_values

    user_config = source.get("userConfig")
    if user_config is not None:
        perdura = extensions.get("dev.perdura")
        perdura_values = dict(perdura) if isinstance(perdura, Mapping) else {}
        perdura_values["config"] = _normalize_user_config(
            user_config,
            vendor_namespace=vendor_namespace,
            location=location,
        )
        extensions["dev.perdura"] = perdura_values
    if extensions:
        manifest["extensions"] = extensions
    return manifest


def _normalize_user_config(
    value: object,
    *,
    vendor_namespace: str,
    location: Path,
) -> dict[str, list[dict[str, object]]]:
    if not isinstance(value, Mapping):
        raise ValueError(
            "Foreign Plugin userConfig must be an object; "
            f"location={location!s} vendor={vendor_namespace!r} value={value!r}"
        )
    required: list[dict[str, object]] = []
    optional: list[dict[str, object]] = []
    for raw_name, raw_field in sorted(value.items(), key=lambda item: str(item[0])):
        if not isinstance(raw_name, str) or not isinstance(raw_field, Mapping):
            raise ValueError(
                "Foreign Plugin userConfig fields must be named objects; "
                f"location={location!s} field={raw_name!r}"
            )
        field_name = raw_name.strip()
        if not field_name:
            raise ValueError(
                "Foreign Plugin userConfig field names must be non-empty; "
                f"location={location!s}"
            )
        field: dict[str, object] = {
            "name": field_name,
            "label": str(raw_field.get("title", field_name)).strip(),
            "description": str(raw_field.get("description", "")).strip(),
            "default": str(raw_field.get("default", "")).strip(),
            "format": "secret" if raw_field.get("sensitive") is True else "",
        }
        (required if raw_field.get("required") is True else optional).append(field)
    return {"required": required, "optional": optional}


def _foreign_mcp_source(
    source_entries: Mapping[str, bytes],
    manifest: Mapping[str, object],
    *,
    vendor_namespace: str,
    location: Path,
) -> dict[str, object] | None:
    inline = manifest.get("mcpServers")
    if isinstance(inline, Mapping):
        return {str(key): value for key, value in inline.items()}
    redirect = inline if isinstance(inline, str) else None
    candidates: tuple[str, ...] = (
        (_CODEX_MCP_PATH,)
        if vendor_namespace == "com.openai.codex"
        else (_CLAUDE_MCP_PATH,)
    )
    if redirect is not None:
        relative = PurePosixPath(redirect)
        if (
            relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
            or relative.as_posix() not in source_entries
        ):
            raise ValueError(
                "Foreign Plugin MCP redirect must name one package-relative file; "
                f"location={location!s} redirect={redirect!r}"
            )
        candidates = (relative.as_posix(),)
    for candidate in candidates:
        content = source_entries.get(candidate)
        if content is not None:
            return _foreign_json_mapping(content, location=location, member=candidate)
    return None


def _normalize_codex_app_manifest(
    manifest: dict[str, object],
    content: bytes,
    *,
    location: Path,
) -> None:
    payload = _foreign_json_mapping(
        content,
        location=location,
        member=_CODEX_APP_PATH,
    )
    try:
        declarations = parse_codex_app_declarations(payload)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "Codex App component is invalid; "
            f"location={location!s} member={_CODEX_APP_PATH!r} reason={error}"
        ) from error
    extensions_value = manifest.get("extensions")
    extensions = dict(extensions_value) if isinstance(extensions_value, Mapping) else {}
    perdura_value = extensions.get("dev.perdura")
    perdura_extension = (
        dict(perdura_value) if isinstance(perdura_value, Mapping) else {}
    )
    if "codex_apps" in perdura_extension:
        raise ValueError(
            "Codex App component conflicts with canonical declaration; "
            f"location={location!s} member={_CODEX_APP_PATH!r}"
        )
    perdura_extension["codex_apps"] = [
        declaration.model_dump(mode="json") for declaration in declarations
    ]
    extensions["dev.perdura"] = perdura_extension
    manifest["extensions"] = extensions


def _normalize_foreign_mcp(
    source: Mapping[str, object], *, location: Path
) -> tuple[dict[str, dict[str, object]], tuple[Violation, ...]]:
    raw_servers = source.get("mcpServers", source)
    if not isinstance(raw_servers, Mapping):
        raise ValueError(
            "Foreign Plugin MCP configuration requires an mcpServers object; "
            f"location={location!s}"
        )
    normalized: dict[str, dict[str, object]] = {}
    warnings: list[Violation] = []
    for raw_key, raw_value in sorted(
        raw_servers.items(), key=lambda item: str(item[0])
    ):
        member = f"mcpServers/{raw_key}"
        if not isinstance(raw_key, str) or not isinstance(raw_value, Mapping):
            warnings.append(_foreign_drop_warning(member))
            continue
        server = {str(key): value for key, value in raw_value.items()}
        transport = server.get("type")
        command = server.get("command")
        url = server.get("url")
        if transport is None:
            if isinstance(command, str) and command.strip() and url is None:
                transport = "stdio"
            elif isinstance(url, str) and url.strip() and command is None:
                transport = "streamable-http"
            else:
                warnings.append(_foreign_drop_warning(member))
                continue
        if transport not in {"stdio", "streamable-http", "sse"}:
            warnings.append(_foreign_drop_warning(member))
            continue
        server["type"] = transport
        for field in ("args", "env", "cwd"):
            if field in server:
                server[field] = _replace_claude_root_placeholders(server[field])
        try:
            parse_mcp_server_declarations({"mcpServers": {raw_key: server}})
        except (TypeError, ValueError):
            warnings.append(_foreign_drop_warning(member))
            continue
        normalized[raw_key] = server
    return normalized, tuple(warnings)


def _replace_claude_root_placeholders(value: object) -> object:
    if isinstance(value, str):
        return value.replace("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}")
    if isinstance(value, list):
        return [_replace_claude_root_placeholders(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_replace_claude_root_placeholders(item) for item in value)
    if isinstance(value, Mapping):
        return {
            str(key): _replace_claude_root_placeholders(item)
            for key, item in value.items()
        }
    return value


def _normalize_claude_commands(
    source_entries: Mapping[str, bytes],
    normalized: Mapping[str, bytes],
    *,
    location: Path,
) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for member, content in sorted(source_entries.items()):
        parts = PurePosixPath(member).parts
        if len(parts) != 2 or parts[0] != "commands" or not member.endswith(".md"):
            continue
        # Claude Code command names may carry underscores or capitals, which the
        # Agent Skills name grammar does not; the Skill takes the hyphenated,
        # lower-case spelling.
        skill_name = re.sub(r"_+", "-", PurePosixPath(parts[1]).stem).lower()
        target = f"skills/{skill_name}/{SKILL_PATH}"
        if target in normalized or target in result:
            raise ValueError(
                "Claude Code command collides with an existing Skill; "
                f"location={location!s} member={member!r} target={target!r}"
            )
        result[target] = _normalize_foreign_skill_document(
            content,
            member=member,
            skill_name=skill_name,
            location=location,
        )
    return result


def _normalize_foreign_skill_document(
    content: bytes,
    *,
    member: str,
    skill_name: str,
    location: Path,
) -> bytes:
    frontmatter, body = _foreign_skill_parts(content, location=location, member=member)
    frontmatter["name"] = skill_name
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(
            "Foreign Skill requires a non-empty description; "
            f"location={location!s} member={member!r}"
        )
    # Claude Code lists allowed tools as a YAML list; the Agent Skills field is
    # one space-separated string.
    allowed_tools = frontmatter.get("allowed-tools")
    if isinstance(allowed_tools, list):
        listed = [tool for tool in allowed_tools if isinstance(tool, str)]
        if len(listed) == len(allowed_tools):
            frontmatter["allowed-tools"] = " ".join(listed)
    metadata_value = frontmatter.get("metadata")
    if metadata_value is not None and not isinstance(metadata_value, Mapping):
        raise ValueError(
            "Foreign Skill metadata must be an object; "
            f"location={location!s} member={member!r}"
        )
    metadata = (
        {str(key): str(value) for key, value in metadata_value.items()}
        if isinstance(metadata_value, Mapping)
        else {}
    )
    if "when_to_use" in frontmatter:
        metadata["when_to_use"] = str(frontmatter.pop("when_to_use"))
    allowed = {
        "name",
        "description",
        "license",
        "compatibility",
        "allowed-tools",
        "metadata",
    }
    for field in tuple(frontmatter):
        if field in allowed:
            continue
        metadata[field] = _foreign_text(frontmatter.pop(field))
    canonical_frontmatter: dict[str, object] = {
        key: value for key, value in frontmatter.items() if key != "metadata"
    }
    if metadata:
        canonical_frontmatter["metadata"] = metadata
    rendered = yaml.safe_dump(
        canonical_frontmatter,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    ).encode("utf-8")
    return b"---\n" + rendered + b"---\n" + body.encode("utf-8")


def _foreign_skill_parts(
    content: bytes, *, location: Path, member: str
) -> tuple[dict[str, object], str]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(
            "Foreign Skill must be UTF-8; "
            f"location={location!s} member={member!r} reason={error}"
        ) from error
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(
            "Foreign Skill must start with YAML frontmatter; "
            f"location={location!s} member={member!r}"
        )
    closing = next(
        (index for index, line in enumerate(lines[1:], start=1) if line == "---"),
        None,
    )
    if closing is None:
        raise ValueError(
            "Foreign Skill frontmatter is not closed; "
            f"location={location!s} member={member!r}"
        )
    try:
        raw: object = yaml.safe_load("\n".join(lines[1:closing]))
    except yaml.YAMLError as error:
        raise ValueError(
            "Foreign Skill frontmatter is invalid YAML; "
            f"location={location!s} member={member!r} reason={error}"
        ) from error
    if not isinstance(raw, Mapping):
        raise ValueError(
            "Foreign Skill frontmatter must be an object; "
            f"location={location!s} member={member!r}"
        )
    return (
        {str(key): value for key, value in raw.items()},
        "\n".join(lines[closing + 1 :]),
    )


def _foreign_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _foreign_member_is_removed(member: str) -> bool:
    if member in {
        _CLAUDE_MANIFEST_PATH,
        _CODEX_MANIFEST_PATH,
        _CLAUDE_MCP_PATH,
        _CODEX_MCP_PATH,
        _CODEX_APP_PATH,
    }:
        return True
    return (
        _foreign_member_is_dropped(member)
        or member.startswith(".claude-plugin/")
        or member.startswith(".codex-plugin/")
        or member.startswith("commands/")
    )


def _foreign_member_is_dropped(member: str) -> bool:
    return any(
        member == prefix or member.startswith(f"{prefix}/")
        for prefix in _DROPPED_FOREIGN_PREFIXES
    )


def _foreign_drop_warning(member: str) -> Violation:
    return Violation(
        severity=RuleSeverity.WARNING,
        rule_id=RuleId.MANIFEST_FOREIGN_COMPONENT_DROPPED,
        remediation=Remediation(
            problem=f"foreign component member={member!r} is not a Perdura component",
            fix="Remove the component or add a separately approved Perdura adapter",
            location=member,
        ),
    )


def _deduplicate_warnings(warnings: list[Violation]) -> tuple[Violation, ...]:
    seen: set[tuple[RuleId, str]] = set()
    result: list[Violation] = []
    for warning in warnings:
        key = (warning.rule_id, warning.remediation.location)
        if key in seen:
            continue
        seen.add(key)
        result.append(warning)
    return tuple(result)


def _canonical_json_bytes(document: Mapping[str, object]) -> bytes:
    return canonical_json(document).encode("utf-8")


def _normalize_skill_entries(
    source_entries: dict[str, bytes], *, location: Path
) -> dict[str, bytes]:
    if ENTRYPOINT_PATH in source_entries:
        raise ValueError(
            "Standard Skill source reserves the generated Plugin entrypoint; "
            f"location={location!s} member={ENTRYPOINT_PATH!r}"
        )
    frontmatter = _parse_skill_frontmatter(
        source_entries[SKILL_PATH],
        location=location,
        member=SKILL_PATH,
    )
    name = _required_skill_text(frontmatter, "name", location=location)
    description = _required_skill_text(frontmatter, "description", location=location)
    _validate_skill_directory_name(name, directory=name, location=location)
    version = _skill_version(frontmatter, source_entries, location=location)
    skill_root = f"skills/{name}"
    normalized_entries = {
        f"{skill_root}/{member}": content for member, content in source_entries.items()
    }
    manifest = {
        "$schema": _AGENT_PLUGINS_SCHEMA,
        "name": name,
        "version": version,
        "description": description,
        "extensions": {
            "dev.perdura": {
                "abi": ABI_VERSION,
            }
        },
    }
    generated_entries = dict(normalized_entries)
    generated_entries[MANIFEST_PATH] = _canonical_manifest_bytes(
        json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        location=location,
    )
    return generated_entries


def _parse_skill_frontmatter(
    content: bytes,
    *,
    location: Path,
    member: str,
) -> dict[str, object]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(
            "Standard Skill SKILL.md must be UTF-8; "
            f"location={location!s} member={member!r} reason={error}"
        ) from error
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError(
            "Standard Skill SKILL.md must start with YAML frontmatter; "
            f"location={location!s} member={member!r}"
        )
    closing_index = next(
        (index for index, line in enumerate(lines[1:], start=1) if line == "---"),
        None,
    )
    if closing_index is None:
        raise ValueError(
            "Standard Skill SKILL.md frontmatter is not closed; "
            f"location={location!s} member={member!r}"
        )
    try:
        raw = yaml.safe_load("\n".join(lines[1:closing_index]))
    except yaml.YAMLError as error:
        raise ValueError(
            "Standard Skill SKILL.md frontmatter is invalid YAML; "
            f"location={location!s} member={member!r} reason={error}"
        ) from error
    if not isinstance(raw, dict):
        raise ValueError(
            "Standard Skill SKILL.md frontmatter must be a mapping; "
            f"location={location!s} member={member!r}"
        )
    if any(not isinstance(key, str) for key in raw):
        raise ValueError(
            "Standard Skill SKILL.md frontmatter keys must be strings; "
            f"location={location!s} member={member!r}"
        )
    frontmatter = {key: value for key, value in raw.items()}
    _validate_skill_frontmatter(frontmatter, location=location, member=member)
    return frontmatter


def _validate_skill_frontmatter(
    frontmatter: dict[str, object], *, location: Path, member: str
) -> None:
    # Frontmatter is an extensible metadata surface. Perdura validates fields it
    # consumes, while preserving unknown fields in the original SKILL.md so
    # ecosystem-specific metadata (for example, ``homepage``) cannot make
    # admission fail or acquire unintended runtime semantics.
    metadata = frontmatter.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise ValueError(
                "Standard Skill SKILL.md metadata must be a mapping; "
                f"location={location!s} member={member!r} value={metadata!r}"
            )
        if any(not isinstance(key, str) for key in metadata):
            raise ValueError(
                "Standard Skill SKILL.md metadata keys must be strings; "
                f"location={location!s} member={member!r}"
            )
    for field in ("license", "compatibility", "allowed-tools"):
        value = frontmatter.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(
                "Standard Skill SKILL.md optional frontmatter fields must be strings; "
                f"location={location!s} member={member!r} field={field!r} "
                f"value={value!r}"
            )
    compatibility = frontmatter.get("compatibility")
    if isinstance(compatibility, str) and len(compatibility.strip()) > 500:
        raise ValueError(
            "Standard Skill SKILL.md compatibility must be at most 500 characters; "
            f"location={location!s} member={member!r}"
        )


def _required_skill_text(
    frontmatter: dict[str, object], field: str, *, location: Path
) -> str:
    value = frontmatter.get(field)
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized:
        raise ValueError(
            "Standard Skill SKILL.md must declare non-empty name and description; "
            f"location={location!s} field={field!r} value={value!r}"
        )
    return normalized


def _metadata_text(
    frontmatter: dict[str, object], field: str, *, location: Path, member: str
) -> str:
    metadata = frontmatter.get("metadata")
    if metadata is None:
        return ""
    if not isinstance(metadata, dict):
        raise ValueError(
            "Standard Skill SKILL.md metadata must be a mapping; "
            f"location={location!s} member={member!r}"
        )
    value = metadata.get(field)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(
            "Standard Skill SKILL.md metadata values must be strings; "
            f"location={location!s} member={member!r} field={field!r} value={value!r}"
        )
    return value.strip()


def _validate_skill_directory_name(
    skill_name: str, *, directory: str, location: Path
) -> None:
    if skill_name != directory:
        raise ValueError(
            "Standard Skill SKILL.md name must match its skill directory; "
            f"location={location!s} directory={directory!r} name={skill_name!r}"
        )


def discover_plugin_skills(
    entries: Mapping[str, bytes], *, location: Path = Path("<package>")
) -> PluginSkillDiscovery:
    """Discover exactly the direct ``skills/*/SKILL.md`` package members."""

    declarations: list[PluginSkillDeclaration] = []
    filesystem: list[PluginFilesystemPlaneSpec] = []
    for member in sorted(entries):
        parts = PurePosixPath(member).parts
        if len(parts) != 3 or parts[0] != "skills" or parts[2] != SKILL_PATH:
            continue
        skill_directory = parts[1]
        frontmatter = _parse_skill_frontmatter(
            entries[member],
            location=location,
            member=member,
        )
        name = _required_skill_text(frontmatter, "name", location=location)
        _validate_skill_directory_name(
            name,
            directory=skill_directory,
            location=location,
        )
        description = _required_skill_text(
            frontmatter,
            "description",
            location=location,
        )
        declarations.append(
            PluginSkillDeclaration(
                name=name,
                description=description,
                entrypoint=member,
                when_to_use=_metadata_text(
                    frontmatter,
                    "when_to_use",
                    location=location,
                    member=member,
                ),
            )
        )
        skill_root = f"skills/{skill_directory}"
        for directory in _SKILL_PLANE_DIRS:
            source = f"{skill_root}/{directory}"
            if any(candidate.startswith(f"{source}/") for candidate in entries):
                filesystem.append(
                    PluginFilesystemPlaneSpec(
                        scope=ArtifactCopyScope.RUN,
                        package_relative_source=source,
                        plugin_relative_target=f"skills/{skill_directory}/{directory}",
                    )
                )
    names: dict[str, list[str]] = {}
    for declaration in declarations:
        names.setdefault(declaration.name, []).append(declaration.entrypoint)
    duplicates = {
        name: tuple(members) for name, members in names.items() if len(members) > 1
    }
    if duplicates:
        raise ValueError(
            "Canonical Plugin Skills must have unique names; "
            f"location={location!s} duplicates={duplicates!r}"
        )
    return PluginSkillDiscovery(
        declarations=tuple(declarations),
        filesystem=tuple(filesystem),
    )


def discover_plugin_mcp_servers(
    entries: Mapping[str, bytes], *, location: Path = Path("<package>")
) -> PluginMcpDiscovery:
    """Discover the root ``mcp.json`` component through the canonical archive."""

    content = entries.get(MCP_PATH)
    if content is None:
        return PluginMcpDiscovery()
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as error:
        raise ValueError(
            "Canonical Plugin mcp.json must be UTF-8 JSON; "
            f"location={location!s} member={MCP_PATH!r} "
            f"reason={type(error).__name__}: {error}"
        ) from error
    if not isinstance(payload, Mapping):
        raise ValueError(
            "Canonical Plugin mcp.json must be a JSON object; "
            f"location={location!s} member={MCP_PATH!r} "
            f"actual_type={type(payload).__qualname__!r}"
        )
    try:
        declarations = parse_mcp_server_declarations(payload)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "Canonical Plugin mcp.json contains invalid server declarations; "
            f"location={location!s} member={MCP_PATH!r} "
            f"reason={type(error).__name__}: {error}"
        ) from error
    return PluginMcpDiscovery(declarations=declarations)


def _skill_version(
    frontmatter: dict[str, object],
    source_entries: dict[str, bytes],
    *,
    location: Path,
) -> str:
    value = _metadata_text(
        frontmatter,
        "version",
        location=location,
        member=SKILL_PATH,
    )
    if not value:
        digest = sha256(_canonical_zip(source_entries)).hexdigest()
        return f"0.0.0+{digest[:16]}"
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "Standard Skill version must be a non-empty PEP 440 string; "
            f"location={location!s} value={value!r}"
        )
    normalized = value.strip()
    try:
        Version(normalized)
    except InvalidVersion as error:
        raise ValueError(
            "Standard Skill version must be a valid PEP 440 string; "
            f"location={location!s} value={normalized!r}"
        ) from error
    return normalized


def _archive_entries(content: bytes, *, location: Path) -> dict[str, bytes]:
    if len(content) > _MAX_ARCHIVE_BYTES:
        raise ValueError(
            "read_canonical_plugin_package exceeds archive size limit; "
            f"path={location!s} size={len(content)} limit={_MAX_ARCHIVE_BYTES}"
        )
    try:
        with ZipFile(BytesIO(content), mode="r") as archive:
            infos = tuple(archive.infolist())
            if len(infos) > _MAX_ENTRY_COUNT:
                raise ValueError(
                    "read_canonical_plugin_package exceeds ZIP entry limit; "
                    f"path={location!s} count={len(infos)} limit={_MAX_ENTRY_COUNT}"
                )
            names = tuple(info.filename for info in infos)
            if len(names) != len(frozenset(names)):
                raise ValueError(
                    "read_canonical_plugin_package rejects duplicate ZIP entries; "
                    f"path={location!s} names={names!r}"
                )
            entries: dict[str, bytes] = {}
            total_bytes = 0
            for info in infos:
                _validate_archive_info(info, location=location)
                if info.is_dir():
                    continue
                if info.file_size > _MAX_MEMBER_BYTES:
                    raise ValueError(
                        "read_canonical_plugin_package exceeds ZIP member size limit; "
                        f"path={location!s} entry={info.filename!r} "
                        f"size={info.file_size} limit={_MAX_MEMBER_BYTES}"
                    )
                next_total_bytes = total_bytes + info.file_size
                if next_total_bytes > _MAX_TOTAL_MEMBER_BYTES:
                    raise ValueError(
                        "read_canonical_plugin_package exceeds total ZIP member "
                        f"size limit; path={location!s} size={next_total_bytes} "
                        f"limit={_MAX_TOTAL_MEMBER_BYTES}"
                    )
                entries[info.filename] = archive.read(info)
                total_bytes = next_total_bytes
    except BadZipFile as error:
        raise ValueError(
            f"read_canonical_plugin_package received an invalid ZIP; path={location!s}"
        ) from error
    return entries


def _validate_archive_info(info: ZipInfo, *, location: Path) -> None:
    name = info.filename
    relative = PurePosixPath(name)
    invalid = (
        not name
        or relative.is_absolute()
        or "\\" in name
        or any(part in {"", ".", ".."} for part in relative.parts)
    )
    if invalid:
        raise ValueError(
            "read_canonical_plugin_package rejects unsafe ZIP paths; "
            f"path={location!s} entry={name!r}"
        )
    unix_mode = info.external_attr >> 16
    if unix_mode and stat.S_ISLNK(unix_mode):
        raise ValueError(
            "read_canonical_plugin_package rejects ZIP symlinks; "
            f"path={location!s} entry={name!r}"
        )


def _require_fixed_entries(entries: dict[str, bytes], *, location: Path) -> None:
    if _LEGACY_MANIFEST_PATH in entries:
        raise ValueError(
            "Plugin package contains the deleted legacy manifest; "
            f"location={location!s} legacy={_LEGACY_MANIFEST_PATH!r}"
        )
    if MANIFEST_PATH not in entries:
        raise ValueError(
            "Plugin package requires a manifest; "
            f"location={location!s} missing={MANIFEST_PATH!r}"
        )
    manifest = _parse_manifest(entries[MANIFEST_PATH], location=location)
    if manifest.entrypoint is not None and ENTRYPOINT_PATH not in entries:
        raise ValueError(
            "Plugin package declaring an entrypoint requires its module file; "
            f"location={location!s} entrypoint={manifest.entrypoint!r} "
            f"missing={ENTRYPOINT_PATH!r}"
        )


def _parse_manifest(content: bytes, *, location: Path) -> PluginManifest:
    document = _parse_manifest_document(content, location=location)
    return _manifest_from_document(document, location=location)


def _parse_manifest_document(content: bytes, *, location: Path) -> JsonObject:
    try:
        raw: object = load_json(content.decode("utf-8"))
        return validate_json_object_projection(
            raw,
            location=f"Plugin package manifest; location={location!s}",
        )
    except (UnicodeDecodeError, TypeError, ValueError) as error:
        raise ValueError(
            "Plugin package manifest validation failed; "
            f"location={location!s} reason={error}"
        ) from error


def _manifest_from_document(document: JsonObject, *, location: Path) -> PluginManifest:
    try:
        return PluginManifest.model_validate(document)
    except (TypeError, ValueError) as error:
        raise ValueError(
            "Plugin package manifest validation failed; "
            f"location={location!s} reason={error}"
        ) from error


_KNOWN_MANIFEST_FIELDS = frozenset(
    field.alias or name for name, field in PluginManifest.model_fields.items()
)


def _unknown_manifest_field_warnings(document: JsonObject) -> tuple[Violation, ...]:
    """Warn on top-level manifest keys outside the declared PluginManifest schema."""

    return tuple(
        Violation(
            severity=RuleSeverity.WARNING,
            rule_id=RuleId.MANIFEST_UNKNOWN_FIELD,
            remediation=Remediation(
                problem=f"unknown manifest field {field!r}",
                fix=f"remove '{field}' or correct it to a known manifest field",
                location=f"{MANIFEST_PATH}:{field}",
            ),
        )
        for field in sorted(set(document).difference(_KNOWN_MANIFEST_FIELDS))
    )


def _canonical_manifest_bytes(content: bytes, *, location: Path) -> bytes:
    document = _parse_manifest_document(content, location=location)
    _manifest_from_document(document, location=location)
    return canonical_json(document).encode("utf-8")


def _canonical_zip(entries: dict[str, bytes]) -> bytes:
    output = BytesIO()
    with ZipFile(
        output, mode="w", compression=ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for name, content in sorted(entries.items()):
            info = ZipInfo(name, date_time=_CANONICAL_TIMESTAMP)
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = _CANONICAL_FILE_MODE << 16
            archive.writestr(info, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    return output.getvalue()


__all__ = [
    "MCP_PATH",
    "CanonicalPackageMember",
    "CanonicalPluginArchiveAdapter",
    "PluginMcpDiscovery",
    "PluginPackageContents",
    "PluginPackageContentsCache",
    "PluginSkillDiscovery",
    "build_canonical_plugin_package",
    "build_canonical_source_members",
    "canonical_plugin_package_filename",
    "canonical_plugin_package_from_content",
    "canonical_source_members",
    "discover_plugin_mcp_servers",
    "discover_plugin_skills",
    "materialize_plugin_package_contents",
    "read_canonical_plugin_package",
    "read_plugin_package_contents",
    "validate_plugin_source",
]
