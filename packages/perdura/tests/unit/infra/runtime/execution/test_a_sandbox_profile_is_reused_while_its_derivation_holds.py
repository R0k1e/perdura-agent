"""Behavior: a compiled sandbox profile is reused only while its derivation holds.

The resolver serves every launch, Shell spawn and storage check of a Run. An
acquisition with unchanged inputs and an unchanged filesystem gets the profile
already compiled. A different authority compiles afresh. Object rules are not
an OS authority, so a host read or a stored denial leaves file grants empty.
A filesystem fact the derivation reads, such as the package cache directory or
git's own configuration, compiles afresh so the next spawn sees the current path.
"""

from dataclasses import replace
from pathlib import Path

import pytest
from helpers.context_sandbox_profile import (
    CodeAuthority,
    code_authority,
    compiled_for_code,
)
from helpers.host_environment import real_host_execution_snapshot
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.sandbox import access_profile
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.primitive.identities import ContextId, InstanceId, RunId

_INSTANCE = InstanceId("sandbox-profile-reuse")
_CONTEXT = ContextId("context")
_RUN = RunId("run")


def _host_rule(path: Path, level: PermissionLevel) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id="host-directory",
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=str(path),
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def _authority(*rules: ObjectPermissionRule) -> CodeAuthority:
    record = ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Context",
        instructions="",
        declarations=ContextDeclarations(
            permissions=PermissionConfiguration(rules=rules)
        ),
    )
    return code_authority(record, _INSTANCE)


def _projection(tmp_path: Path) -> ContextFilesystemProjection:
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.TASK,
        workspace_owner_context_id=_CONTEXT,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    return build_context_filesystem_projection(
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
        context_id=_CONTEXT,
        run_id=_RUN,
        roots=roots,
        user_root=roots.workspace,
    )


def _resolver(tmp_path: Path) -> ContextRunSandboxProfileResolver:
    return ContextRunSandboxProfileResolver(
        instance_root=tmp_path / "instance",
        task_environment_cache_root=tmp_path / "task-environments",
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: (),
        protected_storage_directories=lambda: (),
        sealed_runtime_roots=lambda root: (),
        plugin_packages=lambda authority: (),
    )


def _acquire(
    resolver: ContextRunSandboxProfileResolver,
    tmp_path: Path,
    authority: CodeAuthority,
) -> CompiledRunSandboxProfile:
    return compiled_for_code(
        resolver,
        authority,
        projection=_projection(tmp_path),
        runtime_root=tmp_path / "runtime",
        environment_root=tmp_path / "runtime",
        media_inputs_root=tmp_path / "runtime" / "artifacts" / "media-inputs",
        constructor_private_tmp=False,
    )


def _runtime_paths(compiled: CompiledRunSandboxProfile) -> set[str]:
    return set(compiled.profile.runtime_rw_paths)


@pytest.fixture(autouse=True)
def _private_scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir()
    monkeypatch.setattr(access_profile, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))


def test_an_unchanged_acquisition_reuses_the_compiled_profile(tmp_path: Path) -> None:
    granted = tmp_path / "granted"
    granted.mkdir()
    resolver = _resolver(tmp_path)
    authority = _authority(_host_rule(granted, PermissionLevel.READ))

    first = _acquire(resolver, tmp_path, authority)
    second = _acquire(resolver, tmp_path, authority)

    assert first.profile.file_grants == ()
    assert str(granted.resolve()) not in first.profile.file_write_roots
    assert second is first


def test_a_changed_rule_compiles_afresh_without_opening_the_profile(
    tmp_path: Path,
) -> None:
    granted = tmp_path / "granted"
    granted.mkdir()
    resolver = _resolver(tmp_path)
    before = _acquire(
        resolver, tmp_path, _authority(_host_rule(granted, PermissionLevel.READ))
    )
    revoked = _acquire(
        resolver, tmp_path, _authority(_host_rule(granted, PermissionLevel.NONE))
    )
    removed_authority = _authority()
    removed = _acquire(resolver, tmp_path, removed_authority)
    again = _acquire(resolver, tmp_path, removed_authority)

    assert before.profile.file_grants == ()
    assert revoked.profile.file_grants == ()
    assert removed.profile.file_grants == ()
    assert str(granted.resolve()) not in {
        *before.profile.file_write_roots,
        *revoked.profile.file_write_roots,
        *removed.profile.file_write_roots,
    }
    assert revoked is not before
    assert removed is not revoked
    assert again is removed


def test_a_changed_filesystem_fact_compiles_afresh(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    package_cache = tmp_path / "runtime" / "package-cache"
    resolver = _resolver(tmp_path)
    authority = _authority()

    absent = _acquire(resolver, tmp_path, authority)
    package_cache.mkdir(parents=True)
    directory = str(package_cache.resolve())
    present = _acquire(resolver, tmp_path, authority)
    package_cache.rmdir()
    package_cache.symlink_to(elsewhere, target_is_directory=True)
    linked = _acquire(resolver, tmp_path, authority)

    assert directory in _runtime_paths(absent)
    assert directory in _runtime_paths(present)
    assert str(package_cache) not in _runtime_paths(linked)
    assert str(elsewhere.resolve()) in _runtime_paths(linked)
    assert absent.profile.file_grants == ()
    assert present.profile.file_grants == ()
    assert linked.profile.file_grants == ()
    assert present is not absent and linked is not present


def test_a_fact_the_access_profile_reads_compiles_afresh_when_it_changes(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    resolver = replace(
        _resolver(tmp_path),
        host_environment=real_host_execution_snapshot(
            HOME=str(home), XDG_CONFIG_HOME=str(home / ".config")
        ),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.READ_ONLY
        ),
    )
    authority = _authority()
    git_configuration = home / ".gitconfig"

    before = _acquire(resolver, tmp_path, authority)
    git_configuration.write_text("[user]\n\tname = Task\n")
    after = _acquire(resolver, tmp_path, authority)
    unchanged = _acquire(resolver, tmp_path, authority)

    assert str(git_configuration) not in before.profile.file_read_roots
    assert str(git_configuration) in after.profile.file_read_roots
    assert after is not before
    assert unchanged is after
