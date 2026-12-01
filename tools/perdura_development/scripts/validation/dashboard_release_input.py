"""When the Dashboard release input is current, and how it is made current.

The bundle at `packages/perdura/src/perdura/assets/dashboard/` is a build output. It
is gitignored, so no checkout carries it, and it is force-included into every
non-editable wheel, so a checkout without it cannot build one. Two consequences
that look unrelated share this single cause:

  - anything that serves the Dashboard has nothing to serve;
  - seeding a Task environment runs `uv sync --no-editable`, whose wheel build
    refuses the missing forced inclusion (`packages/perdura/hatch_build.py`).

Freshness is a fingerprint of the sources the build consumes, not the presence
of `index.html`: an existence check is what let a stale bundle satisfy the gate,
so browser tests were served assets compiled from source the tree no longer had.

The build's other input is the installed dependency tree, which the fingerprint
deliberately excludes and which `NpmInstall` judges instead. Nothing observed it
before, so an install that had fallen behind the lockfile was reported by the
build, which names the first source file that failed to import rather than the
install that is missing.

Every path is derived from a checkout root rather than from this file's own
location, because the two callers that prepare a worktree operate on a checkout
other than their own.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from enum import StrEnum
from pathlib import Path
from types import FrameType

import portalocker

if __package__:
    from .local_launch_contract import LaunchEffect, local_launch_effect
    from .repository_inventory import repository_inventory
else:
    from local_launch_contract import LaunchEffect, local_launch_effect
    from repository_inventory import repository_inventory
from pydantic import BaseModel, ConfigDict, TypeAdapter, field_validator

_LOCATION = "dashboard_release_input"

_FRONT_END_RELATIVE = Path("apps/dashboard-web")
_RELEASE_INPUT_RELATIVE = Path("packages/perdura/src/perdura/assets/dashboard")
# Build state, not a package resource: the release input directory is copied
# wholesale into the wheel and emptied by `vite build`, so nothing that has to
# outlive a build or stay out of a distribution can live inside it. `.cache` is
# already ignored repository-wide.
_BUILD_STATE_RELATIVE = Path(".cache/dashboard-release-input")
_FINGERPRINT_NAME = "source-fingerprint"
_LOCK_NAME = "build.lock"
# The lock is held across one front-end build. A build takes about a minute; the
# ceiling is what a queue of test workers may wait, not what a build may take.
_BUILD_LOCK_TIMEOUT_SECONDS = 900.0

# `node_modules` is the installed dependency tree, which the lockfile already
# identifies exactly and which a prepared worktree owns as a lock-compatible
# Worktrunk CoW clone or a local npm install. Dot-directories are tool caches written while the
# build runs. Reading either would make the fingerprint depend on state the
# sources do not determine.
_INSTALLED_DEPENDENCIES = "node_modules"
# The bundle carries its dependencies, so the manifests that pin them are
# sources of it even though they sit above the front-end root.
_DEPENDENCY_MANIFESTS = ("package.json", "package-lock.json")
_GENERATION_INPUTS = (
    "schemas/openapi/public-v1.json",
    "schemas/openapi/ui-v1.json",
    "schemas/openapi/bridge-v1.json",
    "apps/dashboard-web/orval.config.ts",
    "apps/dashboard-web/scripts/finalize-generated-api.mjs",
)
_LOCKFILE_NAME = "package-lock.json"
# npm writes this inside the tree it installed, as its own record of what it put
# there. It is the only observable that moves when and only when the install
# moves; the directories under `node_modules` are npm's layout decision, and the
# lockfile alone says nothing about whether anybody ran an install.
_INSTALL_RECORD_NAME = ".package-lock.json"
# A shortfall of 449 reads as noise, and the first few name the cause as well as
# all of them do. The full count is reported beside them.
_NAMED_SHORTFALL_LIMIT = 10
_INSTALL_COMMAND = "mise exec -- npm ci"
_WORKTREE_PREPARE_COMMAND = "just workspace-open <branch> <base>"


class _LockedPackage(BaseModel):
    """One entry of a lockfile's `packages` map, in the part that is compared."""

    model_config = ConfigDict(frozen=True)

    version: str | None = None
    # npm resolves optional entries per platform: this repository's lockfile
    # pins 85 it will never install on any one machine. Requiring them would
    # refuse every healthy tree npm has ever produced.
    optional: bool = False


class _Lockfile(BaseModel):
    """Either lockfile: what a checkout pins, or what an install holds."""

    model_config = ConfigDict(frozen=True)

    packages: dict[str, _LockedPackage] = {}


_LOCKFILE = TypeAdapter(_Lockfile)


class NpmInstallState(StrEnum):
    """Whether an installed dependency tree holds what its lockfile pins."""

    SATISFIED = "satisfied"
    UNSATISFIED = "unsatisfied"


class NpmInstall(BaseModel):
    """The npm dependency tree one checkout reaches, judged against its lockfile.

    `package-lock.json` says what this checkout pins; `node_modules/.package-
    lock.json` is npm's record of what it installed. They agree exactly when the
    install is this checkout's, and disagree the moment a delivery moves the
    lockfile past an install, a worktree is never provisioned, or a worktree
    reaches an install belonging to another tree. Those are three descriptions
    of one disagreement, which is why one comparison answers all of them.
    """

    model_config = ConfigDict(frozen=True)

    checkout_root: Path

    @field_validator("checkout_root")
    @classmethod
    def _resolve(cls, value: Path) -> Path:
        return value.resolve()

    @property
    def installed_tree(self) -> Path:
        return self.checkout_root / _INSTALLED_DEPENDENCIES

    @property
    def lockfile(self) -> Path:
        return self.checkout_root / _LOCKFILE_NAME

    @property
    def install_record(self) -> Path:
        return self.installed_tree / _INSTALL_RECORD_NAME

    @property
    def install_root(self) -> Path:
        """The checkout an install would have to run in to change this tree.

        A prepared worktree owns its dependency tree. Worktrunk may create a
        lock-compatible CoW clone, but the clone resolves inside this checkout;
        otherwise npm installs a worktree-local tree. The tree names its owner.
        """
        if not self.installed_tree.is_dir():
            return self.checkout_root
        return self.installed_tree.resolve().parent

    def _packages(self, path: Path) -> dict[str, _LockedPackage]:
        if not path.is_file():
            return {}
        return _LOCKFILE.validate_python(
            json.loads(path.read_text(encoding="utf-8"))
        ).packages

    def _pinned(self) -> dict[str, _LockedPackage]:
        """Every package an install of this checkout has to hold.

        npm keys the checkout itself under the empty string; it is not a
        directory under `node_modules` and is never installed.
        """
        return {
            name: package
            for name, package in self._packages(self.lockfile).items()
            if name != "" and not package.optional
        }

    def shortfall(self) -> tuple[str, ...]:
        """Every reason this install does not hold what the lockfile pins.

        Empty for a checkout that pins nothing: every pinned package is
        installed is vacuously true of an empty lockfile, and that is what keeps
        a checkout with no npm dependencies from being refused for having no
        `node_modules`.
        """
        pinned = self._pinned()
        if not pinned:
            return ()
        if not self.installed_tree.is_dir():
            return (f"no installed dependency tree at {self.installed_tree}",)
        if not self.install_record.is_file():
            return (f"no npm install record at {self.install_record}",)
        installed = self._packages(self.install_record)
        reasons: list[str] = []
        for name, package in sorted(pinned.items()):
            held = installed.get(name)
            if held is None:
                reasons.append(f"{name}@{package.version} is not installed")
                continue
            if held.version != package.version:
                reasons.append(
                    f"{name}@{package.version} is installed at {held.version}"
                )
        return tuple(reasons)

    def state(self) -> NpmInstallState:
        if self.shortfall():
            return NpmInstallState.UNSATISFIED
        return NpmInstallState.SATISFIED

    def require_satisfied(self) -> None:
        """Refuse before anything that reads the tree reports this as its own."""

        reasons = self.shortfall()
        if not reasons:
            return
        named = ", ".join(reasons[:_NAMED_SHORTFALL_LIMIT])
        raise RuntimeError(
            f"[{_LOCATION}.NpmInstall.require_satisfied] the installed npm "
            "dependency tree does not hold what this checkout pins, so a "
            "front-end command would fail on a source file that imports one of "
            f"these rather than on the install; unsatisfied={named} "
            f"unsatisfied_count={len(reasons)} "
            f"checkout_root={str(self.checkout_root)!r} "
            f"lockfile={str(self.lockfile)!r} "
            f"installed_tree={str(self.installed_tree)!r} "
            f"install_root={str(self.install_root)!r} "
            f"expected=`{_INSTALL_COMMAND}` in {self.install_root}, or "
            f"`{_WORKTREE_PREPARE_COMMAND} {self.checkout_root}` "
            "for a plan worktree that was never prepared"
        )


class ReleaseInputState(StrEnum):
    """What a checkout holds for the Dashboard to serve."""

    ABSENT = "absent"
    STALE = "stale"
    FRESH = "fresh"


class DashboardReleaseInput(BaseModel):
    """The Dashboard release input of one checkout."""

    model_config = ConfigDict(frozen=True)

    checkout_root: Path

    @field_validator("checkout_root")
    @classmethod
    def _resolve(cls, value: Path) -> Path:
        return value.resolve()

    @property
    def front_end_root(self) -> Path:
        return self.checkout_root / _FRONT_END_RELATIVE

    @property
    def release_input_directory(self) -> Path:
        return self.checkout_root / _RELEASE_INPUT_RELATIVE

    @property
    def index(self) -> Path:
        return self.release_input_directory / "index.html"

    @property
    def npm_install(self) -> NpmInstall:
        return NpmInstall(checkout_root=self.checkout_root)

    @property
    def build_state_directory(self) -> Path:
        return self.checkout_root / _BUILD_STATE_RELATIVE

    @property
    def fingerprint_path(self) -> Path:
        return self.build_state_directory / _FINGERPRINT_NAME

    @property
    def lock_path(self) -> Path:
        return self.build_state_directory / _LOCK_NAME

    @property
    def build_command(self) -> tuple[str, ...]:
        """The one command that produces the release input.

        `mise` supplies the pinned node and npm; an unpinned npm resolves the
        peer-dependency tree differently and emits a different bundle.
        """
        return (
            "mise",
            "exec",
            "--",
            "npm",
            "--prefix",
            str(self.front_end_root),
            "run",
            "build",
        )

    def source_paths(self) -> tuple[tuple[str, Path], ...]:
        """Every file the build reads, as (checkout-relative path, path) pairs."""

        front_end = self.front_end_root
        if not front_end.is_dir():
            raise RuntimeError(
                f"[{_LOCATION}.source_paths] the front-end source is absent; "
                f"front_end_root={str(front_end)!r} "
                f"checkout_root={str(self.checkout_root)!r} "
                f"expected=a directory holding the Dashboard front-end sources"
            )
        collected: list[tuple[str, Path]] = []
        front_end_relative = front_end.relative_to(self.checkout_root).as_posix()
        for relative in repository_inventory(self.checkout_root):
            if not (
                relative == front_end_relative
                or relative.startswith(f"{front_end_relative}/")
            ):
                continue
            nested = Path(relative).relative_to(front_end_relative)
            if (
                _INSTALLED_DEPENDENCIES in nested.parts
                or nested.parts[:2] == ("src", "generated")
                or any(part.startswith(".") for part in nested.parts[:-1])
            ):
                continue
            path = self.checkout_root / relative
            if path.is_file():
                collected.append((relative, path))
        for relative in _DEPENDENCY_MANIFESTS:
            manifest = self.checkout_root / relative
            if manifest.is_file():
                collected.append((relative, manifest))
        for relative in _GENERATION_INPUTS:
            source = self.checkout_root / relative
            if source.is_file():
                collected.append((relative, source))
        return tuple(sorted(collected))

    def source_fingerprint(self) -> str:
        """One digest over the name and content of every source."""

        digest = hashlib.sha256()
        for relative, path in self.source_paths():
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def state(self) -> ReleaseInputState:
        """Whether this checkout holds a release input matching its sources."""

        current = self.source_fingerprint()
        if not self.index.is_file():
            return ReleaseInputState.ABSENT
        recorded = self.fingerprint_path
        if not recorded.is_file():
            return ReleaseInputState.STALE
        if recorded.read_text(encoding="utf-8").strip() != current:
            return ReleaseInputState.STALE
        return ReleaseInputState.FRESH

    def ensure_current(self) -> ReleaseInputState:
        """Build the release input unless it already matches its sources.

        Returns the state observed before acting, so a caller can report whether
        it paid for a build. Concurrent callers are real: each test worker is its
        own process and reaches this at session start, and `vite build` empties
        the output directory, so two of them at once destroy each other's work.

        A build is due exactly when the installed tree has to be right, and for
        the same reason: a moved `package.json` or `package-lock.json` changes
        the fingerprint and the install together, and a checkout that never
        built has never installed either.
        """

        observed = self.state()
        if observed is ReleaseInputState.FRESH:
            return observed
        self.npm_install.require_satisfied()
        self.build_state_directory.mkdir(parents=True, exist_ok=True)
        print(
            f"[{_LOCATION}] the Dashboard release input is {observed.value}; "
            f"building it from {self.front_end_root}",
            flush=True,
        )
        with portalocker.Lock(
            self.lock_path, mode="a", timeout=_BUILD_LOCK_TIMEOUT_SECONDS
        ):
            if self.state() is ReleaseInputState.FRESH:
                return observed
            self._build()
        return observed

    def require_current(self) -> None:
        """Check the prepared input without compiling or installing anything."""
        self.npm_install.require_satisfied()
        state = self.state()
        if state is not ReleaseInputState.FRESH:
            raise RuntimeError(
                f"{_LOCATION}: prepared input is {state.value}; "
                "run mise exec -- just prepare"
            )

    def materialize_prepared(self, source: Path, fingerprint: str) -> None:
        """Replace the ignored output with matching prepared bytes, without building."""
        if not (source / "index.html").is_file():
            raise RuntimeError(
                "Prepared Dashboard input is missing; run mise exec -- just prepare"
            )
        self.npm_install.require_satisfied()
        self.build_state_directory.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(
            self.lock_path, mode="a", timeout=_BUILD_LOCK_TIMEOUT_SECONDS
        ):
            if self.state() is ReleaseInputState.FRESH:
                return
            if self.source_fingerprint() != fingerprint:
                raise RuntimeError(
                    "Dashboard sources changed during prepared-input selection"
                )
            if self.release_input_directory.exists():
                shutil.rmtree(self.release_input_directory)
            shutil.copytree(source, self.release_input_directory)
            _publish_text(self.fingerprint_path, fingerprint)
        self.require_current()

    def _build(self) -> None:
        expected = self.source_fingerprint()
        # Output is not captured: a build takes about a minute, and swallowing
        # its progress reproduces the silence this whole derivation exists to
        # remove. The caller's own capture decides where it lands.
        completed = subprocess.run(
            self.build_command,
            cwd=self.checkout_root,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"[{_LOCATION}._build] the Dashboard release input does not "
                f"build; front_end_root={str(self.front_end_root)!r} "
                f"command={' '.join(self.build_command)!r} "
                f"exit_code={completed.returncode} "
                f"expected=typecheck, lint, bundle and theme emission all pass"
            )
        if not self.index.is_file():
            raise RuntimeError(
                f"[{_LOCATION}._build] the build reported success but emitted "
                f"no release input; index={str(self.index)!r} "
                f"front_end_root={str(self.front_end_root)!r} "
                f"expected=an emitted index.html"
            )
        _publish_text(self.fingerprint_path, expected)


__all__ = [
    "DashboardReleaseInput",
    "NpmInstall",
    "NpmInstallState",
    "ReleaseInputState",
]


def _publish_text(path: Path, text: str) -> None:
    """Replace one fingerprint only after its temporary file is complete."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def report_release_state(checkout: Path) -> None:
    """Print freshness without compiling or installing anything."""

    from validation_cache import validation_cache_root

    authority = DashboardReleaseInput(checkout_root=checkout)
    print(
        json.dumps(
            {
                "state": authority.state().value,
                "fingerprint": authority.source_fingerprint(),
                "cache_dir": str(validation_cache_root(checkout)),
            },
            separators=(",", ":"),
        )
    )


def _cancel_generated_api(_signal: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _observe_generation_caller() -> None:
    # The npm entrance alone holds the write end; its death cancels ownership.
    os.read(sys.stdin.fileno(), 1)
    os.kill(os.getpid(), signal.SIGTERM)


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Under the existing generation lock, the prepared Node executable runs only the checked-in ensure-generated-api owner, installed orval and finalizer; its arguments add only the generation-owner and force switches, and descendant launch effects remain audited.",
)
def _prepare_generated_api(
    checkout_root: Path, node_executable: str, *, force: bool
) -> int:
    state_directory = checkout_root / ".cache/dashboard-generated-api"
    state_directory.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGINT, _cancel_generated_api)
    signal.signal(signal.SIGTERM, _cancel_generated_api)
    threading.Thread(target=_observe_generation_caller, daemon=True).start()
    # Blocking OS acquisition joins the owner without a polling/retry loop.
    with (state_directory / "generation.lock").open("a") as lock_file:
        portalocker.lock(lock_file, portalocker.LOCK_EX)
        command = [
            node_executable,
            str(
                checkout_root / _FRONT_END_RELATIVE / "scripts/ensure-generated-api.mjs"
            ),
            "--generation-owner",
        ]
        if force:
            command.append("--force")
        # The worker retains the same OS lock if its supervisor dies abruptly.
        with subprocess.Popen(
            command,
            cwd=checkout_root,
            start_new_session=True,
            pass_fds=(lock_file.fileno(),),
        ) as generation:
            try:
                return generation.wait()
            finally:
                if generation.poll() is None:
                    os.killpg(generation.pid, signal.SIGTERM)
                    try:
                        generation.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(generation.pid, signal.SIGKILL)
                        generation.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Own Dashboard client preparation.")
    parser.add_argument("--generated-api", type=Path)
    parser.add_argument("--node")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--release-state",
        type=Path,
        help="Print freshness for one checkout and do not build",
    )
    arguments = parser.parse_args()
    if arguments.release_state is not None:
        if (
            arguments.generated_api is not None
            or arguments.node is not None
            or arguments.force
        ):
            parser.error(
                "--release-state does not build or accept generation arguments"
            )
        try:
            report_release_state(arguments.release_state.resolve())
        except KeyboardInterrupt:
            sys.exit(130)
        sys.exit(0)
    if arguments.generated_api is None or arguments.node is None:
        parser.error("--generated-api and --node are required")
    try:
        sys.exit(
            _prepare_generated_api(
                arguments.generated_api.resolve(),
                arguments.node,
                force=arguments.force,
            )
        )
    except KeyboardInterrupt:
        sys.exit(130)
