"""Explicit preparation and offline validation of checkout-owned inputs.

`just prepare` owns dependency, hook and sealed-runtime installation. Signetum
calls `--check` after stdlib dependency materialization for member and detached
ready trees; that path only proves prepared inputs and derives declaration docs.
Both paths report one OperationResult line.
"""

from __future__ import annotations

import errno
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Annotated

import anyio
import typer
from perdura.infra.config.host_environment import TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
from perdura.infra.plugin.builtin_declaration_documents import (
    write_builtin_declaration_documents,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.execution.task_environment import (
    publish_shared_task_environment,
    require_shared_task_environment,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SealedRuntimeBound,
    SharedTaskEnvironmentCache,
)
from validation.dashboard_release_input import DashboardReleaseInput, NpmInstall
from validation.git_command import GitCommandError, git_output
from validation.local_launch_contract import LaunchEffect, local_launch_effect
from validation.operation_result import OperationResult, OperationStatus
from validation.prepared_environment import (
    PreparationMissing,
    copy_prepared_tree,
    dependency_identity,
    mark_dependencies,
    preparation_root,
    prepared_runtime_cache_lease,
    protected_prepared_runtimes,
    publish_dependencies,
    record_prepared_runtime,
    report_rebuild,
    require_rebuildable,
)
from validation.prepared_hooks import prepare_hooks

_OPERATION = "worktree-prepare"
_RECENT_RUNTIME_ALLOWANCE = 8
_RUNTIME_BUILD_INPUT_BUDGET_BYTES = 2 * 1024**3


def prune_runtime_cache(worktree: Path) -> dict[str, object]:
    """Reclaim unused prepared runtimes from the repository-owned cache."""
    with prepared_runtime_cache_lease(worktree, exclusive=True) as cache_root:
        protected = protected_prepared_runtimes(worktree, cache_root)
        cache = SharedTaskEnvironmentCache(
            cache_root,
            bound=SealedRuntimeBound(
                keep=_RECENT_RUNTIME_ALLOWANCE,
                uv_cache_max_bytes=_RUNTIME_BUILD_INPUT_BUDGET_BYTES,
            ),
        )
        evicted = cache.evict_unprotected(
            protected, keep_recent=_RECENT_RUNTIME_ALLOWANCE
        )
        reclaimed_build_input_bytes = cache.reclaim_build_inputs()
    return {
        "cache": str(cache_root),
        "protected": sorted(protected),
        "recent_allowance": _RECENT_RUNTIME_ALLOWANCE,
        "evicted": evicted,
        "reclaimed_build_input_bytes": reclaimed_build_input_bytes,
    }


class PreparationRefused(Exception):
    def __init__(self, *, cause: str, context: str, expected: str) -> None:
        super().__init__(cause)
        self.cause = cause
        self.context = context
        self.expected = expected


def _environment() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if name in TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
    }


def _run(arguments: tuple[str, ...], *, cwd: Path | None = None) -> tuple[int, str]:
    completed = subprocess.run(  # noqa: S603 -- fixed tool argv, no shell
        arguments,
        check=False,
        cwd=cwd,
        env=_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.returncode, completed.stdout + completed.stderr


def _git(worktree: Path, *arguments: str) -> str:
    try:
        return git_output(worktree, *arguments).strip()
    except GitCommandError as error:
        raise PreparationRefused(
            cause="Git command failed",
            context=f"worktree={worktree} command={' '.join(arguments)} stderr={error.stderr.strip()!r}",
            expected="a valid registered Git worktree",
        ) from error


def _main_checkout(worktree: Path) -> Path:
    common = Path(
        _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    return common.resolve().parent


def _wt_json(executable: str, worktree: Path, *arguments: str) -> Mapping[str, object]:
    """Invoke the available Worktrunk binary with every identity-bearing option explicit."""
    template = _main_checkout(worktree) / ".worktrees" / "{{ branch | sanitize }}"
    returncode, output = _run(
        (
            executable,
            "--config-set",
            "list.json-schema=2",
            "--config-set",
            f"worktree-path={json.dumps(str(template))}",
            "-C",
            str(worktree),
            *arguments,
            "--format",
            "json",
        ),
        cwd=worktree,
    )
    payload: object = None
    if returncode == 0:
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            payload = None
    if not isinstance(payload, dict):
        raise PreparationRefused(
            cause="Worktrunk command failed",
            context=f"worktree={worktree} arguments={arguments!r} output={output.strip()[-2000:]!r}",
            expected="the Worktrunk operation to answer one JSON object",
        )
    return payload


_GIT_TRUE = frozenset({"true", "yes", "on", "1"})


def _git_config(worktree: Path, *arguments: str) -> str | None:
    """Read one Git configuration value; an unset key reads as None."""
    try:
        return git_output(worktree, "config", *arguments).strip()
    except GitCommandError as error:
        if error.returncode == 1:
            return None
        raise PreparationRefused(
            cause="Git command failed",
            context=f"worktree={worktree} command=config {' '.join(arguments)} stderr={error.stderr.strip()!r}",
            expected="a valid registered Git worktree",
        ) from error


def _worktree_config_enabled(worktree: Path) -> bool:
    value = _git_config(worktree, "--get", "extensions.worktreeConfig")
    return value is not None and value.lower() in _GIT_TRUE


def _enable_worktree_config(worktree: Path, common: Path) -> None:
    """Let every worktree carry its own configuration; idempotent and repository-wide.

    Git then also reads `config.worktree` in each worktree's Git directory. As
    git-worktree(1) requires, a true core.bare and any core.worktree move from
    the shared config to the main worktree's `config.worktree`.
    """
    if _worktree_config_enabled(worktree):
        return
    shared = str(common / "config")
    main = str(common / "config.worktree")
    _git(worktree, "config", "--file", shared, "extensions.worktreeConfig", "true")
    bare = _git_config(worktree, "--file", shared, "--get", "core.bare")
    if bare is not None and bare.lower() in _GIT_TRUE:
        _git(worktree, "config", "--file", main, "core.bare", bare)
        _git(worktree, "config", "--file", shared, "--unset", "core.bare")
    location = _git_config(worktree, "--file", shared, "--get", "core.worktree")
    if location is not None:
        _git(worktree, "config", "--file", main, "core.worktree", location)
        _git(worktree, "config", "--file", shared, "--unset", "core.worktree")


def _deployed(deployment: Path, sources: Mapping[str, bytes]) -> bool:
    return all(
        (deployment / name).is_file() and (deployment / name).read_bytes() == content
        for name, content in sources.items()
    )


def _prepare_commit_hook(worktree: Path, *, install: bool) -> Path:
    """Bind this worktree's commit hooks to the deployment of their own sources.

    `commit-msg` checks the proposed message; `pre-commit` judges the staged
    files with the cheapest existing static authorities. `reference-transaction`
    forwards to the optional machine-local Signetum commit check.

    Deployments are content-addressed in the Git common directory; the binding
    lives in the worktree's own `config.worktree`, so worktrees whose hook
    sources differ never overwrite each other. The shared core.hooksPath is
    only the fallback that guards worktrees which never prepared.
    """
    common = Path(
        _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    deployments = common / "perdura" / "commit-hooks"
    sources = {
        "commit-msg": (worktree / ".githooks" / "commit-msg").read_bytes(),
        "check_commit_message_format.py": (
            worktree / ".github" / "ci" / "checks" / "check_commit_message_format.py"
        ).read_bytes(),
        "pre-commit": (worktree / ".githooks" / "pre-commit").read_bytes(),
        "reference-transaction": (
            worktree / ".githooks" / "reference-transaction"
        ).read_bytes(),
        "staged_checks.py": (
            worktree
            / "tools"
            / "perdura_development"
            / "scripts"
            / "validation"
            / "staged_checks.py"
        ).read_bytes(),
    }
    fingerprint = sha256()
    for name, content in sources.items():
        fingerprint.update(name.encode("utf-8") + b"\0" + content + b"\0")
    deployment = deployments / fingerprint.hexdigest()
    if not install:
        if not _deployed(deployment, sources):
            raise PreparationRefused(
                cause="commit hook preparation is missing or stale",
                context=f"worktree={worktree}",
                expected="run mise exec -- just prepare",
            )
        if _git_config(worktree, "--get", "core.hooksPath") == str(deployment):
            return deployment
        if not _worktree_config_enabled(worktree):
            raise PreparationRefused(
                cause="prepared commit hook is not active",
                context=f"worktree={worktree}",
                expected="run mise exec -- just prepare",
            )
        # Materialize the binding of an already published deployment, e.g. in
        # a detached ready tree that was never prepared. Nothing is installed.
        _git(worktree, "config", "--worktree", "core.hooksPath", str(deployment))
        return deployment
    deployments.mkdir(parents=True, exist_ok=True)
    with (deployments / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not deployment.exists():
            with TemporaryDirectory(dir=deployments, prefix="prepare-") as staging:
                staged = Path(staging) / "hooks"
                staged.mkdir()
                for name, content in sources.items():
                    (staged / name).write_bytes(content)
                (staged / "commit-msg").chmod(0o755)
                (staged / "pre-commit").chmod(0o755)
                (staged / "reference-transaction").chmod(0o755)
                staged.rename(deployment)
        if not _deployed(deployment, sources):
            raise ValueError(f"shared commit hook deployment is corrupt: {deployment}")
        _enable_worktree_config(worktree, common)
        _git(worktree, "config", "--worktree", "core.hooksPath", str(deployment))
        fallback = _git_config(
            worktree, "--file", str(common / "config"), "--get", "core.hooksPath"
        )
        if fallback is None or not (Path(fallback) / "commit-msg").is_file():
            _git(
                worktree,
                "config",
                "--file",
                str(common / "config"),
                "core.hooksPath",
                str(deployment),
            )
    return deployment


def _uv_sync(worktree: Path) -> str:
    if (worktree / ".venv").is_symlink():
        raise PreparationRefused(
            cause="the application environment is a legacy shared symlink",
            context=f"worktree={worktree}",
            expected="an independent worktree-owned environment",
        )
    existing = (worktree / ".venv").is_dir()
    returncode, output = _run(
        (
            "uv",
            "sync",
            "--locked",
            "--all-extras",
            "--dev",
            "--project",
            str(worktree),
        )
    )
    if returncode != 0:
        raise PreparationRefused(
            cause="the worktree environment could not be materialized",
            context=f"worktree={worktree} output={output.strip()[-2000:]!r}",
            expected="one locked uv sync to succeed",
        )
    return "present" if existing else "created"


def _lock_versions(path: Path) -> dict[str, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    packages = payload.get("packages") if isinstance(payload, dict) else None
    if not isinstance(packages, dict):
        return {}
    versions: dict[str, str | None] = {}
    for name, package in packages.items():
        if not isinstance(name, str) or not isinstance(package, dict):
            continue
        version = package.get("version")
        if (version is None or isinstance(version, str)) and package.get(
            "optional"
        ) is not True:
            versions[name] = version
    return versions


def _lock_compatible_for_copy(source: Path, target: Path) -> bool:
    target_versions = _lock_versions(target / "package-lock.json")
    installed_versions = _lock_versions(source / "node_modules" / ".package-lock.json")
    return bool(target_versions) and all(
        installed_versions.get(name) == version
        for name, version in target_versions.items()
    )


def _prepare_node_dependencies(worktree: Path) -> dict[str, str]:
    if not (worktree / "package-lock.json").is_file():
        return {"copy_on_write": "not-applicable", "npm_install": "not-applicable"}
    for relative in ("node_modules", "apps/dashboard-web/node_modules"):
        legacy_link = worktree / relative
        if legacy_link.is_symlink():
            raise PreparationRefused(
                cause="legacy dependency symlink reaches another checkout",
                context=f"worktree={worktree} link={legacy_link} target={legacy_link.resolve()}",
                expected="a Worktrunk copy-on-write tree or a worktree-local npm install",
            )
    source = _main_checkout(worktree)
    preparation = "fallback-local-install"
    worktrunk = which("wt")
    if (
        source != worktree
        and worktrunk is not None
        and (worktree / ".config/wt.toml").is_file()
        and _lock_compatible_for_copy(source, worktree)
    ):
        try:
            _wt_json(
                worktrunk,
                worktree,
                "step",
                "copy-ignored",
                "--from",
                str(source),
                "--to",
                str(worktree),
                "--require-include",
            )
            preparation = "prepared"
        except PreparationRefused:
            preparation = "fallback-local-install"
    target_install = NpmInstall(checkout_root=worktree)
    if target_install.state().value != "satisfied":
        returncode, output = _run(("mise", "exec", "--", "npm", "ci"), cwd=worktree)
        if returncode != 0:
            raise PreparationRefused(
                cause="npm ci failed",
                context=f"worktree={worktree} output={output.strip()[-2000:]!r}",
                expected="npm ci to pass on the selected tree",
            )
        target_install = NpmInstall(checkout_root=worktree)
    return {"copy_on_write": preparation, "npm_install": target_install.state().value}


def _dashboard_input(target: Path, *, install: bool) -> str:
    dashboard = DashboardReleaseInput(checkout_root=target)
    fingerprint = dashboard.source_fingerprint()
    artifact = preparation_root(target) / "dashboard" / fingerprint
    # A merged batch, or a member that edited the Dashboard, has source no
    # prepared bundle matches. Building it from the already prepared npm
    # dependencies installs nothing, so the check builds and publishes it
    # rather than refusing; missing npm dependencies still refuse.
    if install or (
        dashboard.state().value != "fresh" and not (artifact / "index.html").is_file()
    ):
        dashboard.ensure_current()
        if not artifact.exists():
            artifact.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(
                dir=artifact.parent, prefix="prepare-"
            ) as directory:
                staging = Path(directory) / "input"
                copy_prepared_tree(dashboard.release_input_directory, staging)
                try:
                    staging.rename(artifact)
                except OSError as error:
                    if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                        raise
                    if not (artifact / "index.html").is_file():
                        raise ValueError(
                            "Concurrent Dashboard preparation is incomplete"
                        ) from error
    elif dashboard.state().value != "fresh":
        if not (artifact / "index.html").is_file():
            raise PreparationRefused(
                cause="Dashboard preparation is missing or stale",
                context=f"worktree={target}",
                expected="run mise exec -- just prepare",
            )
        # Vite owns this ignored output. Materializing its prepared bytes does
        # not run a compiler or install any dependency.
        dashboard.materialize_prepared(artifact, fingerprint)
    return dashboard.state().value


def _require_source_bindings(target: Path) -> None:
    """Refuse editable imports that reach a different checkout's source."""
    for module, relative in (
        ("perdura.infra", "packages/perdura/src/perdura/infra"),
        ("perdura.abi", "packages/perdura-abi/src/perdura/abi"),
        ("perdura.sdk", "packages/perdura-sdk/src/perdura/sdk"),
        ("perdura.cli", "apps/perdura-cli/src/perdura/cli"),
    ):
        spec = importlib.util.find_spec(module)
        locations = tuple(spec.submodule_search_locations or ()) if spec else ()
        expected = (target / relative).resolve()
        if not locations or any(
            Path(location).resolve() != expected for location in locations
        ):
            raise PreparationRefused(
                cause="prepared editable source belongs to another checkout",
                context=f"module={module} expected={expected} observed={locations}",
                expected="run mise exec -- just prepare in the selected checkout",
            )


def prepare_worktree(worktree: Path, *, install: bool = True) -> dict[str, object]:
    target = worktree.resolve()
    if Path(_git(target, "rev-parse", "--show-toplevel")).resolve() != target:
        raise ValueError("Preparation must name the exact checkout root")
    commit_hooks = _prepare_commit_hook(target, install=install)
    if install:
        environment = _uv_sync(target)
        dependencies = _prepare_node_dependencies(target)
        prepare_hooks(target)
        returncode, output = _run(
            (
                "mise",
                "exec",
                "--",
                "cargo",
                "fetch",
                "--locked",
                "--manifest-path",
                str(target / "apps/dashboard-desktop/src-tauri/Cargo.toml"),
            ),
            cwd=target,
        )
        if returncode != 0:
            raise PreparationRefused(
                cause="desktop dependency preparation failed",
                context=output[-2000:],
                expected="the locked Cargo dependencies to be fetched explicitly",
            )
    else:
        environment = "prepared"
        NpmInstall(checkout_root=target).require_satisfied()
        dependencies = {"npm_install": "prepared"}
    _require_source_bindings(target)
    release_input = _dashboard_input(target, install=install)
    plugin_root = target / "packages/perdura/src/perdura/plugins"
    written = write_builtin_declaration_documents(
        destination=plugin_root / "builtin_declarations",
        packages=canonical_builtin_plugin_packages(source_root=plugin_root / "builtin"),
    )
    with prepared_runtime_cache_lease(target) as cache_root:
        entry = anyio.run(
            publish_shared_task_environment
            if install
            else require_shared_task_environment,
            cache_root,
        )
        record_prepared_runtime(target, cache_root, entry)
    if install:
        publish_dependencies(target)
        mark_dependencies(target)
    return {
        "worktree": str(target),
        "commit_hooks": str(commit_hooks),
        "environment": environment,
        "dependencies": dependencies,
        "dashboard_release_input": release_input,
        "builtin_declaration_documents": len(written),
    }


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The check entry fixes install=False, validates source bindings and proves the existing seed entry without invoking its builder.",
)
def check_worktree(worktree: Path) -> dict[str, object]:
    """Validate one checkout through the fixed installation-free branch."""
    return prepare_worktree(worktree, install=False)


def rebuild_stale_worktree(worktree: Path) -> dict[str, object]:
    """Check one checkout, and prepare it from its own tree where it is stale.

    The gate's prepare step runs this. A clean check installs nothing. A refused
    check runs the explicit preparation, which rebuilds only invalidated parts
    from the tree's lockfiles and sources, then checks again. A tree with
    unstaged or untracked changes refuses before anything is rebuilt.
    """
    try:
        fields = check_worktree(worktree)
        published = (
            preparation_root(worktree)
            / "dependencies"
            / dependency_identity(worktree.resolve())
            / "manifest.json"
        )
        if published.is_file():
            return {**fields, "rebuilt": None}
        cause = "dependency preparation is not published for this tree"
    except PreparationRefused as refusal:
        cause = f"{refusal.cause}: {refusal.context}"
    except (OSError, ValueError, RuntimeError) as error:
        cause = str(error)
    try:
        require_rebuildable(worktree.resolve())
    except PreparationMissing as error:
        raise PreparationRefused(
            cause="stale preparation cannot be rebuilt in a dirty tree",
            context=f"worktree={worktree} stale={cause} status={error}",
            expected="commit or stage the changes, then rerun the gate",
        ) from error
    started = time.monotonic()
    prepare_worktree(worktree)
    report_rebuild("preparation", cause, started)
    return {**check_worktree(worktree), "rebuilt": cause}


def main(
    worktree: Annotated[Path, typer.Option()],
    check: Annotated[bool, typer.Option("--check")] = False,
    rebuild_stale: Annotated[bool, typer.Option("--rebuild-stale")] = False,
    prune_runtime_cache_only: Annotated[
        bool, typer.Option("--prune-runtime-cache")
    ] = False,
) -> None:
    """Prepare only invalidated workspace-owned dependencies and derivatives."""
    operation = (
        "worktree-prune-runtime-cache" if prune_runtime_cache_only else _OPERATION
    )
    try:
        if prune_runtime_cache_only and (check or rebuild_stale):
            raise ValueError("--prune-runtime-cache is a separate maintenance action")
        if rebuild_stale and not check:
            raise ValueError("--rebuild-stale qualifies --check")
        fields = (
            prune_runtime_cache(worktree)
            if prune_runtime_cache_only
            else rebuild_stale_worktree(worktree)
            if rebuild_stale
            else check_worktree(worktree)
            if check
            else prepare_worktree(worktree)
        )
    except (OSError, ValueError, RuntimeError) as error:
        refusal = PreparationRefused(
            cause="worktree preparation is unavailable",
            context=str(error),
            expected="run mise exec -- just prepare",
        )
        result = OperationResult.build(
            operation,
            OperationStatus.INFRASTRUCTURE_ERROR,
            cause=refusal.cause,
            context=refusal.context,
            expected=refusal.expected,
        )
        print(result.line())
        raise typer.Exit(code=result.exit_code) from error
    except PreparationRefused as refusal:
        result = OperationResult.build(
            operation,
            OperationStatus.INFRASTRUCTURE_ERROR,
            cause=refusal.cause,
            context=refusal.context,
            expected=refusal.expected,
        )
        print(result.line())
        print(result.diagnostic(), file=sys.stderr)
        raise typer.Exit(code=result.exit_code) from refusal
    print(OperationResult.build(operation, OperationStatus.PASSED, fields).line())


if __name__ == "__main__":
    typer.run(main)
