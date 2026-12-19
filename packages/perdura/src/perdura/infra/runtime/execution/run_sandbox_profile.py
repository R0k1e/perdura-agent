"""Build a sandbox profile from one admitted Run's sandbox mode."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    SANDBOX_TEMPORARY_DIRECTORY,
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
    sandbox_profile_write_veto,
)
from perdura.abi.execution.sandbox_policy import (
    EscalationKind,
    GrantExtent,
    path_is_protected,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.persistence.context.layout import (
    runtime_environment_root,
    writable_artifact_roots,
)
from perdura.infra.persistence.instance.protected_storage import private_storage_roots
from perdura.infra.persistence.instance.store_layout import instance_api_token_path
from perdura.infra.runtime.sandbox.access_profile import (
    access_seed_from_sandbox,
    base_sandbox_profile,
    confined_protected_roots,
    runtime_process_home,
)
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.temp_root import sandbox_temp_root
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceBinding,
    FilesystemSourceRegistry,
    source_binding,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.directives import RunActivation
from perdura.primitive.identities import ContextId, InstanceId


def _granted_write_roots(
    policy: CurrentFilePolicy,
    sources: FilesystemSourceRegistry,
    facts: FilesystemFacts,
    ownership: tuple[PermissionRequirement, ...],
) -> tuple[Path, ...]:
    """The paths outside the writable roots a grant lets a scheduled command write.

    Each is a path an Always-allow entry, a workspace grant or the subscription's
    own Allow once names, that exists as itself and lies outside protected
    storage, and that the current policy admits a write of. A path that does
    not exist yet is written through a granted folder that holds it.
    """

    private = policy.lineage.instance_private_root
    home = policy.home if policy.home is not None else Path.home()
    roots: list[Path] = []
    for entry in (*policy.lineage.always_allow, *policy.granted):
        if entry.kind is not EscalationKind.WRITE_OUTSIDE or entry.target == "*":
            continue
        path = Path(entry.target)
        if (
            not path.is_absolute()
            or path in roots
            or path_is_protected(
                path,
                home=home,
                instance_private_root=None if private is None else Path(private),
            )
            or not facts.exists(path)
            or facts.resolved(path) != path
        ):
            continue
        try:
            target = sources.object_at(
                path,
                extent=FilesystemObjectExtent.DIRECTORY
                if entry.extent is GrantExtent.CONTAINING
                else FilesystemObjectExtent.EXACT,
            )
        except (PermissionError, ValueError):
            continue
        decision = policy.resolve(
            (PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE),),
            ownership=ownership,
        )
        if decision.allowed and not decision.missing and not decision.denied:
            roots.append(path)
    return tuple(roots)


def _outside_scoped_roots(root: str, scoped_roots: tuple[str, ...]) -> bool:
    """Whether a protected path is not already covered by a scoped denial.

    Both the spelled path and its resolved path count. ``/tmp`` and
    ``/private/tmp`` are one directory on macOS, and denying either spelling
    of ``_instance`` hides the runtime cache the process has to read.
    """

    candidate = Path(root).resolve()
    return not any(
        candidate == (scoped_path := Path(scoped).resolve())
        or candidate.is_relative_to(scoped_path)
        for scoped in scoped_roots
    )


def _unconfined_profile() -> SandboxProfile:
    """full-access compiles no confining profile and grants no object rule.

    Isolation already released means the same: no OS sandbox. Network off is
    a Host check on that path, not a seatbelt or bwrap denial. The profile
    carries no exclusions, scoped roots, refusals, protected writes or grants.
    """

    return SandboxProfile(
        profile_id="sandbox-profile-v0",
        file_read_roots=("/",),
        file_write_roots=("/",),
        process_mode=ProcessMode.ALLOW,
        network=True,
    )


@dataclass(frozen=True)
class CompiledRunSandboxProfile:
    profile: SandboxProfile
    sources: FilesystemSourceRegistry
    ownership: tuple[PermissionRequirement, ...]
    bindings: tuple[PlannedFilesystemBinding, ...]


def _source_binding(
    facts: FilesystemFacts,
    instance_id: InstanceId,
    root: Path,
    namespace: FilesystemNamespace,
    owner: ContextId | None,
    *,
    logical_root: str | None = None,
) -> FilesystemSourceBinding:
    return source_binding(
        instance_id,
        root,
        namespace,
        owner,
        logical_root=logical_root,
        resolve=facts.resolved,
    )


# Enough for every Run a Host serves at once to keep its few distinct profiles.
_KEPT_PROFILES = 64


@dataclass(frozen=True)
class _DerivationInputs:
    """What the Host states a derivation from, read at every acquisition."""

    protected_storage_roots: tuple[Path, ...]
    protected_storage_directories: tuple[Path, ...]
    sealed_runtime_roots: tuple[Path, ...]
    plugin_packages: tuple[PluginModulePackage, ...]
    private_storage_roots: tuple[Path, ...]


@dataclass(frozen=True)
class _KeptProfile:
    inputs: tuple[object, ...]
    facts: FilesystemFacts
    compiled: CompiledRunSandboxProfile


class _KeptProfiles:
    """Compiled profiles, each reused while its inputs and facts are unchanged."""

    def __init__(self) -> None:
        self._kept: list[_KeptProfile] = []
        self._lock = threading.Lock()

    def find(self, inputs: tuple[object, ...]) -> CompiledRunSandboxProfile | None:
        with self._lock:
            candidates = [kept for kept in self._kept if kept.inputs == inputs]
        for kept in candidates:
            # Asked outside the lock: each answer is a filesystem read.
            holds = kept.facts.hold()
            with self._lock:
                if kept not in self._kept:
                    continue
                self._kept.remove(kept)
                if holds:
                    self._kept.insert(0, kept)
                    return kept.compiled
        return None

    def keep(
        self,
        inputs: tuple[object, ...],
        facts: FilesystemFacts,
        compiled: CompiledRunSandboxProfile,
    ) -> None:
        if not facts.consistent:
            return
        with self._lock:
            self._kept.insert(0, _KeptProfile(inputs, facts, compiled))
            del self._kept[_KEPT_PROFILES:]


@dataclass(frozen=True)
class ContextRunSandboxProfileResolver:
    """Compile a Run's sandbox profile, reusing one whose derivation still holds.

    A profile is reused only for exactly the same activation (with its current
    file policy value, so every grant and revocation), projection, roots and
    launch flags, the same Host-stated protected, sealed, plugin and private
    roots, and only while every filesystem answer its derivation read is
    unchanged; anything else compiles afresh. Permission decisions and
    held-source checks are not part of the profile and still run at every use.
    """

    instance_root: Path
    task_environment_cache_root: Path
    host_environment: HostExecutionSnapshot
    host_execution: HostExecutionPolicy
    protected_storage_roots: Callable[[], tuple[Path, ...]]
    protected_storage_directories: Callable[[], tuple[Path, ...]]
    sealed_runtime_roots: Callable[[Path], tuple[Path, ...]]
    plugin_packages: Callable[[ResolvedContext], tuple[PluginModulePackage, ...]]
    _kept: _KeptProfiles = field(
        default_factory=_KeptProfiles, init=False, repr=False, compare=False
    )

    def __call__(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None = None,
        isolation_released: bool = False,
        constructs_process_home: bool = True,
    ) -> CompiledRunSandboxProfile:
        self._require_run_projection(activation, projection)
        return self.compile_for_owner(
            policy=activation.file_policy,
            configuration=activation.run.configuration,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=constructor_private_tmp,
            runtime_ipc_root=runtime_ipc_root,
            isolation_released=isolation_released,
            publication_only=False,
            constructs_process_home=constructs_process_home,
        )

    def publication_profile(
        self,
        *,
        activation: RunActivation,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
    ) -> SandboxProfile:
        """This Run's profile for the Host storage publication guard only.

        Hard private storage, Host storage scoping and protected-write roots
        remain unpublished. Native protected-read exclusions do not block
        preparation of a Host source; current File authorization, including
        read-protected approval, still precedes every actual read. The exact
        operator-token source clips scoping without authorizing its content.
        """
        self._require_run_projection(activation, projection)
        return self.compile_for_owner(
            policy=activation.file_policy,
            configuration=activation.run.configuration,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=False,
            runtime_ipc_root=None,
            isolation_released=False,
            publication_only=True,
            constructs_process_home=True,
        ).profile

    @staticmethod
    def _require_run_projection(
        activation: RunActivation, projection: ContextFilesystemProjection
    ) -> None:
        invocation = activation.run.invocation
        if (projection.context_id, projection.run_id) != (
            invocation.context_id,
            invocation.run_id,
        ):
            raise ValueError("Sandbox filesystem projection belongs to another Run")

    def compile_for_owner(
        self,
        *,
        policy: CurrentFilePolicy,
        configuration: ResolvedContext,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None,
        isolation_released: bool,
        publication_only: bool,
        constructs_process_home: bool,
    ) -> CompiledRunSandboxProfile:
        if (
            projection.context_id != policy.context_id
            or configuration.lineage[-1].context_id != policy.context_id
        ):
            raise ValueError("Sandbox filesystem projection belongs to another Context")
        derived = _DerivationInputs(
            protected_storage_roots=self.protected_storage_roots(),
            protected_storage_directories=self.protected_storage_directories(),
            sealed_runtime_roots=self.sealed_runtime_roots(environment_root),
            plugin_packages=self.plugin_packages(configuration),
            private_storage_roots=private_storage_roots(self.instance_root),
        )
        inputs: tuple[object, ...] = (
            policy,
            configuration,
            projection,
            runtime_root,
            environment_root,
            media_inputs_root,
            constructor_private_tmp,
            runtime_ipc_root,
            isolation_released,
            publication_only,
            constructs_process_home,
            derived,
        )
        kept = self._kept.find(inputs)
        if kept is not None:
            return kept
        facts = FilesystemFacts()
        compiled = self._compile(
            facts=facts,
            policy=policy,
            projection=projection,
            runtime_root=runtime_root,
            environment_root=environment_root,
            media_inputs_root=media_inputs_root,
            constructor_private_tmp=constructor_private_tmp,
            runtime_ipc_root=runtime_ipc_root,
            isolation_released=isolation_released,
            publication_only=publication_only,
            derived=derived,
            constructs_process_home=constructs_process_home,
        )
        self._kept.keep(inputs, facts, compiled)
        return compiled

    def _compile(
        self,
        *,
        facts: FilesystemFacts,
        policy: CurrentFilePolicy,
        projection: ContextFilesystemProjection,
        runtime_root: Path,
        environment_root: Path,
        media_inputs_root: Path,
        constructor_private_tmp: bool,
        runtime_ipc_root: Path | None,
        isolation_released: bool,
        publication_only: bool,
        derived: _DerivationInputs,
        constructs_process_home: bool = True,
    ) -> CompiledRunSandboxProfile:
        sandbox = policy.lineage.sandbox
        # full-access, and any boundary that already released isolation, is
        # not a confining profile. Personal is writable only for
        # workspace-write while the OS sandbox is still on.
        unconfined = isolation_released or sandbox is SandboxMode.FULL_ACCESS
        projection = projection.model_copy(
            update={
                "personal_writable": sandbox is SandboxMode.WORKSPACE_WRITE
                and not unconfined
            }
        )
        # Geometry is normalized once within this synchronous compilation.
        # Permission resolution and later held-source liveness stay uncached.
        canonical_paths: dict[Path, Path] = {}
        path_parts: dict[Path, tuple[str, ...]] = {}

        def canonical(path: Path) -> Path:
            existing = canonical_paths.get(path)
            if existing is None:
                existing = facts.resolved(path)
                canonical_paths[path] = existing
            return existing

        def within(path: Path | str, root: Path | str) -> bool:
            child, parent = Path(path), Path(root)
            child_parts = path_parts.setdefault(child, child.parts)
            parent_parts = path_parts.setdefault(parent, parent.parts)
            return child_parts[: len(parent_parts)] == parent_parts

        protected = derived.protected_storage_roots
        sealed_roots = derived.sealed_runtime_roots
        packages = derived.plugin_packages
        plugin_source_roots = tuple(
            canonical(path)
            for package in packages
            for path in (
                (package.root,)
                if package.lease_lock is None
                else (package.root, package.lease_lock)
            )
        )
        if facts.is_symlink(projection.reference_inputs_root):
            raise ValueError("Reference input directory cannot be a symbolic link")
        protected_writes = (
            *protected,
            *sealed_roots,
            *plugin_source_roots,
            canonical(projection.reference_inputs_root),
        )
        process_home = runtime_process_home(
            facts=facts,
            host_environment=self.host_environment,
            host_execution=self.host_execution,
            runtime_root=runtime_root,
            merged_root=Path(sandbox_temp_root(facts)),
            # Only a boundary that constructs the copy-on-write view gets one.
            # full-access and a released boundary see the real home. A run
            # that selected a weaker boundary than the Host's sees no home
            # the Host policy would otherwise assemble for it.
            isolation_released=unconfined or not constructs_process_home,
        )
        constructed_sources = (
            *projection.source_bindings(policy.instance_id, resolve=facts.resolved),
            _source_binding(
                facts,
                policy.instance_id,
                runtime_root,
                FilesystemNamespace.TASK,
                projection.context_id,
                logical_root="/runtime",
            ),
            _source_binding(
                facts,
                policy.instance_id,
                environment_root,
                FilesystemNamespace.TASK,
                projection.context_id,
                logical_root="/environment",
            ),
            _source_binding(
                facts,
                policy.instance_id,
                media_inputs_root,
                FilesystemNamespace.TASK,
                projection.context_id,
                logical_root="/media-inputs",
            ),
            *(
                (
                    _source_binding(
                        facts,
                        policy.instance_id,
                        runtime_ipc_root,
                        FilesystemNamespace.TASK,
                        projection.context_id,
                        logical_root="/runtime-ipc",
                    ),
                )
                if runtime_ipc_root is not None
                else ()
            ),
            *(
                _source_binding(
                    facts, policy.instance_id, root, FilesystemNamespace.HOST, None
                )
                for root in (*sealed_roots, *plugin_source_roots)
            ),
        )
        planned_sources = (
            # Read any file needs a Host source at the root. A longer Task
            # source later in this list still wins at the same native root.
            _source_binding(
                facts,
                policy.instance_id,
                Path("/"),
                FilesystemNamespace.HOST,
                None,
            ),
            *(
                (
                    FilesystemSourceBinding(
                        native_root=Path(SANDBOX_TEMPORARY_DIRECTORY),
                        identity=FilesystemIdentity(
                            instance_id=policy.instance_id,
                            namespace=FilesystemNamespace.TASK,
                            owner_context_id=projection.context_id,
                            path=SANDBOX_TEMPORARY_DIRECTORY,
                        ),
                    ),
                )
                if constructor_private_tmp
                else ()
            ),
            *(
                (
                    _source_binding(
                        facts,
                        policy.instance_id,
                        Path(process_home.host_home),
                        FilesystemNamespace.TASK,
                        projection.context_id,
                        logical_root="/home",
                    ),
                )
                if process_home is not None
                else ()
            ),
            *constructed_sources,
        )
        # Match construction order: the concrete projection and runtime sources
        # replace earlier input/overlay placements at the same native root.
        sources = FilesystemSourceRegistry(
            instance_id=policy.instance_id,
            bindings=tuple(
                {
                    binding.native_root: binding
                    for binding in planned_sources
                    if binding.identity.namespace is not FilesystemNamespace.HOST
                    or facts.exists(binding.native_root)
                }.values()
            ),
        )
        ownership_defaults = list(
            projection.ownership(policy.instance_id, resolve=facts.resolved)
        )
        if constructor_private_tmp:
            ownership_defaults.append(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        instance_id=policy.instance_id,
                        namespace=FilesystemNamespace.TASK,
                        owner_context_id=projection.context_id,
                        path=SANDBOX_TEMPORARY_DIRECTORY,
                        extent=FilesystemObjectExtent.DIRECTORY,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
        for root in (runtime_root, environment_root, media_inputs_root):
            ownership_defaults.append(
                PermissionRequirement(
                    object=sources.object_at(
                        canonical(root), extent=FilesystemObjectExtent.DIRECTORY
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
        if runtime_ipc_root is not None:
            ownership_defaults.append(
                PermissionRequirement(
                    object=sources.object_at(
                        canonical(runtime_ipc_root),
                        extent=FilesystemObjectExtent.DIRECTORY,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
        if process_home is not None:
            ownership_defaults.append(
                PermissionRequirement(
                    object=FilesystemPermissionObject(
                        instance_id=policy.instance_id,
                        namespace=FilesystemNamespace.TASK,
                        owner_context_id=projection.context_id,
                        path="/home",
                        extent=FilesystemObjectExtent.DIRECTORY,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
            )
        ownership = tuple(dict.fromkeys(ownership_defaults))
        if unconfined and not publication_only:
            return CompiledRunSandboxProfile(
                profile=_unconfined_profile(),
                sources=sources,
                ownership=ownership,
                # Unconfined launches still pin their actual cwd through a
                # native view. The Host root is that view, rather than an
                # empty plan that cannot attest any directory.
                bindings=()
                if publication_only
                else (
                    PlannedFilesystemBinding(
                        destination=SandboxFileRange(
                            path="/", extent=FilesystemObjectExtent.DIRECTORY
                        ),
                        identity=sources.object_at(
                            Path("/"), extent=FilesystemObjectExtent.DIRECTORY
                        ).identity,
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
            )
        owned_roots: list[tuple[Path, FileAccess]] = []
        for _, root, access in projection._capability_roots(resolve=facts.resolved):
            # read-only does not write the workspace or the Personal
            # directory. The agentdir stays writable through the runtime
            # root, not through this capability.
            confined_access = (
                FileAccess.READ_ONLY if sandbox is SandboxMode.READ_ONLY else access
            )
            requirement = PermissionRequirement(
                object=sources.object_at(root, extent=FilesystemObjectExtent.EXACT),
                level=PermissionLevel.READ_WRITE
                if confined_access is FileAccess.READ_WRITE
                else PermissionLevel.READ,
            )
            decision = policy.resolve((requirement,), ownership=ownership)
            if decision.allowed:
                owned_roots.append((root, confined_access))
        if policy.subscription_id is not None:
            owned_roots.extend(
                (root, FileAccess.READ_WRITE)
                for root in _granted_write_roots(policy, sources, facts, ownership)
                if all(root != owned for owned, _ in owned_roots)
            )
        capability_roots = tuple(owned_roots)
        seed = access_seed_from_sandbox(
            sandbox,
            workdir=projection.workdir,
            agent_root=projection.shared_root,
            personal_root=projection.user_root,
        )
        roots_with_memory = capability_roots
        scoped_roots = (
            canonical(self.instance_root),
            canonical(self.task_environment_cache_root),
        )
        excluded_roots = tuple(
            canonical(root) for root in derived.private_storage_roots
        )
        scoped_grants = tuple(
            canonical(root)
            for root in (
                *(root for root, _ in roots_with_memory),
                projection.workdir,
                runtime_root,
                environment_root,
                media_inputs_root,
                *((runtime_ipc_root,) if runtime_ipc_root is not None else ()),
                *sealed_roots,
                *plugin_source_roots,
            )
            if any(
                within(canonical(root), scoped) and canonical(root) != scoped
                for scoped in scoped_roots
            )
            and not any(
                within(canonical(root), excluded) for excluded in excluded_roots
            )
            and not any(
                within(excluded, canonical(root)) for excluded in excluded_roots
            )
        )
        # Scoped denial already covers non-overlapping entries, so retained
        # Contexts add no request-time scan.
        runtime_excluded_roots = tuple(
            root
            for root in excluded_roots
            if not any(within(root, scoped) for scoped in scoped_roots)
            or any(
                within(root, grant) or within(grant, root) for grant in scoped_grants
            )
        )
        environment = runtime_environment_root(environment_root)
        if facts.is_symlink(environment):
            raise ValueError("Run environment root cannot be a symbolic link")
        profile = base_sandbox_profile(
            facts=facts,
            host_filesystem=self.host_execution.host_filesystem,
            host_environment=self.host_environment,
            task_interpreter=environment / "bin" / "python",
            process_home=process_home,
            access_seed=seed,
            workdir=projection.workdir,
            runtime_root=runtime_root,
            storage_dir=projection.shared_root,
            protected_storage_roots=protected,
            protected_storage_directories=derived.protected_storage_directories,
            sealed_runtime_roots=sealed_roots,
            file_scoped_roots=scoped_roots,
            file_scoped_grants=scoped_grants,
            file_excluded_roots=runtime_excluded_roots,
            capability_roots=roots_with_memory,
            host_read_roots=not publication_only,
        )
        artifact_roots = writable_artifact_roots(
            runtime_root / "artifacts",
            media_inputs_root,
            is_symlink=facts.is_symlink,
        )
        compiled_profile = profile.model_copy(
            update={
                "file_protected_write_roots": tuple(
                    str(canonical(root)) for root in protected_writes
                ),
                # Object rules are not an OS authority. Writable roots come
                # from the sandbox mode. Grants stay empty so a read grant
                # cannot remount a write root read-only.
                "file_refusals": (),
                "file_grants": (),
                "network": policy.lineage.network,
                # Spellings and resolved paths, appended after the base
                # profile so a symlink does not drop the name the user sees.
                # ``~/.git-credentials`` is not a protected path. A protected
                # path that already sits inside a scoped root is not repeated
                # as a hard exclusion: the scoped denial hides it except the
                # Host's grants, and the runtime cache under ``_instance`` is
                # one of those grants. A second denial of the whole directory
                # would hide the bootstrap config and the process would exit
                # before it connected. The API token is not a grant.
                "file_excluded_roots": tuple(
                    dict.fromkeys(
                        (
                            *profile.file_excluded_roots,
                            *(
                                root
                                for root in confined_protected_roots(
                                    self.host_environment,
                                    facts,
                                    instance_private_root=policy.lineage.instance_private_root,
                                )
                                if _outside_scoped_roots(
                                    root, profile.file_scoped_roots
                                )
                            ),
                        )
                    )
                ),
                "runtime_ro_paths": tuple(
                    dict.fromkeys(
                        (
                            *profile.runtime_ro_paths,
                            *(
                                str(root)
                                for _, root, access in projection._capability_roots(
                                    resolve=facts.resolved
                                )
                                if access is FileAccess.READ_ONLY
                            ),
                            *(str(root) for root in plugin_source_roots),
                            str(canonical(projection.reference_inputs_root)),
                        )
                    )
                ),
                # Context providers share these stable writable staging roots.
                "runtime_rw_paths": tuple(
                    dict.fromkeys(
                        (
                            *profile.runtime_rw_paths,
                            str(canonical(environment)),
                            str(canonical(runtime_root / "package-cache")),
                            *(
                                (str(canonical(runtime_ipc_root)),)
                                if runtime_ipc_root is not None
                                else ()
                            ),
                            *(str(canonical(root)) for root in artifact_roots),
                        )
                    )
                ),
            }
        )
        if publication_only:
            return CompiledRunSandboxProfile(
                profile=compiled_profile.model_copy(
                    update={
                        "file_excluded_roots": tuple(
                            str(root) for root in excluded_roots
                        ),
                        # Publication of this exact Host-owned source is not
                        # permission to read it. Its protected-read requirement
                        # still waits for current policy authorization.
                        "file_grants": (
                            SandboxFileGrant(
                                path=str(
                                    canonical(
                                        instance_api_token_path(self.instance_root)
                                    )
                                ),
                                extent=FilesystemObjectExtent.EXACT,
                                level=PermissionLevel.READ,
                            ),
                        ),
                    }
                ),
                sources=sources,
                ownership=ownership,
                bindings=(),
            )
        destinations: set[SandboxFileRange] = set()
        for default in ownership_defaults:
            if isinstance(default.object, FilesystemPermissionObject):
                destinations.update(
                    SandboxFileRange(path=item.path, extent=item.extent)
                    for item in sources.native_ranges(default.object)
                )
        package_cache = runtime_root / "package-cache"
        if facts.is_dir(package_cache):
            # The package service constructs this cache through the held Task
            # runtime source before its process starts. Both confined modes
            # may write the host path that backs /runtime/package-cache.
            destinations.add(
                SandboxFileRange(
                    path=str(canonical(package_cache)),
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
            )
        bindings: list[PlannedFilesystemBinding] = []
        for destination in sorted(
            destinations, key=lambda item: (item.path, item.extent.value)
        ):
            covering_sources = tuple(
                binding
                for binding in sources.bindings
                if within(destination.path, binding.native_root)
            )
            actual_source = max(
                covering_sources, key=lambda item: len(item.native_root.parts)
            )
            if (
                constructor_private_tmp
                and actual_source.native_root == Path(SANDBOX_TEMPORARY_DIRECTORY)
                and actual_source.identity.namespace is FilesystemNamespace.TASK
                and actual_source.identity.path == SANDBOX_TEMPORARY_DIRECTORY
            ):
                # The constructor supplies this empty private filesystem. Its
                # descendants are not Host inputs to bind before that birth.
                continue
            target = sources.object_at(
                Path(destination.path), extent=FilesystemObjectExtent.EXACT
            )
            write = PermissionRequirement(
                object=target, level=PermissionLevel.READ_WRITE
            )
            read = PermissionRequirement(object=target, level=PermissionLevel.READ)
            if policy.resolve(
                (write,), ownership=tuple(ownership_defaults)
            ).permits_effect:
                level = PermissionLevel.READ_WRITE
            elif policy.resolve(
                (read,), ownership=tuple(ownership_defaults)
            ).permits_effect:
                level = PermissionLevel.READ
            else:
                continue
            confined_readonly = sandbox is SandboxMode.READ_ONLY and not any(
                within(destination.path, root)
                for root in compiled_profile.runtime_rw_paths
            )
            if confined_readonly or sandbox_profile_write_veto(
                compiled_profile, destination.path
            ):
                level = PermissionLevel.READ
            bindings.append(
                PlannedFilesystemBinding(
                    destination=destination, identity=target.identity, level=level
                )
            )
        return CompiledRunSandboxProfile(
            profile=compiled_profile,
            sources=sources,
            ownership=ownership,
            bindings=tuple(bindings),
        )
