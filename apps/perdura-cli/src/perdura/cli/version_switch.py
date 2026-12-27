"""Switch a source checkout's installed version without losing a way back.

One transaction serves `perdura update` and `perdura update --rollback`: it
snapshots the selected Instance's stores, moves the checkout, reruns its
installer and starts the installed version's Host on the Instance with
`perdura start --check-and-stop`, which opens every Context once and stops.
A Context that was already unreadable before the switch is named and does not
fail it.
That check listens on a port the system assigns, so whatever already listens
on the configured Dashboard port cannot fail it. A failure restores the
snapshot and the commit the switch started from.
A confirmed switch drops the snapshot and records the commit it left as the
checkout's previous version. When the installed version converted the stores, its
Host kept a backup of them, and `--rollback` returns to that.

Moving the checkout rewrites the source this process was imported from, so
everything the transaction runs afterwards is imported at module load.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, unique
from functools import partial
from pathlib import Path
from time import monotonic

import anyio
import psutil
from anyio import CancelScope
from anyio.abc import Process
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.instance.upgrade_backup import (
    UpgradeBackupManifest,
    UpgradeRestore,
    backup_announcement,
    described_context,
    described_version,
    discard_upgrade_backup,
    finish_upgrade_restore,
    forget_later_switch,
    forget_return_revision,
    mark_backup_announced,
    note_later_switch,
    read_upgrade_backup,
    read_upgrade_restore,
    restore_upgrade_backup,
    set_aside_root,
)
from perdura.infra.persistence.instance.upgrade_progress import (
    UPGRADE_PROGRESS_MARK,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    discard_upgrade_snapshot,
    read_upgrade_snapshot,
    restore_upgrade_snapshot,
    take_upgrade_snapshot,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockState,
    InstanceLockUnavailable,
    instance_lock_path,
)
from pydantic import BaseModel, ConfigDict, ValidationError

PREVIOUS_VERSION_REF = "refs/perdura/previous-version"
# A local read answers in a fraction of a second. A read of the remote also waits
# for the network and for a person who types a passphrase.
_LOCAL_GIT_READ_SECONDS = 30.0
_NETWORK_GIT_READ_SECONDS = 120.0
_HOST_STOP_SECONDS = 120.0
_LOG_TAIL_LINES = 40
_INTERRUPTED_EXIT_CODE = 130


@unique
class VersionSwitch(StrEnum):
    UPDATE = "update"
    REPAIR = "repair"
    ROLLBACK = "rollback"


@dataclass(frozen=True)
class SourceCheckout:
    """The tracked checkout an installation runs from, and the tools it needs."""

    root: Path
    git: str
    bash: str

    @property
    def installer(self) -> Path:
        return self.root / "scripts" / "install.sh"

    @property
    def launcher(self) -> Path:
        return self.root / ".venv-production" / "bin" / "perdura"

    def installed_version_issue(self, installed_version: str) -> str | None:
        manifest = self.root / "packages" / "perdura" / "pyproject.toml"
        try:
            project = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project")
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            project = None
        expected = project.get("version") if isinstance(project, dict) else None
        if not isinstance(expected, str) or not expected:
            return "The source checkout does not declare a readable Perdura version."
        if installed_version != expected:
            return (
                f"The installed Perdura version is {installed_version}; "
                f"the source checkout declares {expected}."
            )
        return None

    def git_command(self, *arguments: str) -> tuple[str, ...]:
        return (self.git, "-C", self.root.as_posix(), *arguments)

    def pull_command(self) -> tuple[str, ...]:
        return self.git_command("pull", "--ff-only")

    def install_command(self) -> tuple[str, ...]:
        return (self.bash, self.installer.as_posix())


def _processor_seconds(pid: int) -> float:
    try:
        used = psutil.Process(pid).cpu_times()
    except psutil.Error:
        # It has just ended; the wait for its end says so.
        return 0.0
    return used.user + used.system


@dataclass(frozen=True)
class HostPatience:
    """When the Host of a check counts as standing still.

    It has then neither written a line nor used ``work_seconds`` of processor for
    ``still_seconds``. One that only waits uses less than a second in that time.
    """

    still_seconds: float = 600.0
    work_seconds: float = 10.0
    look_seconds: float = 1.0
    now: Callable[[], float] = monotonic
    processor_seconds: Callable[[int], float] = _processor_seconds


DEFAULT_HOST_PATIENCE = HostPatience()


class StepFailed(Exception):
    """One step of a version switch failed; nothing after it ran."""

    def __init__(self, summary: str, exit_code: int, detail: str | None = None) -> None:
        self.summary = summary
        self.exit_code = exit_code
        self.detail = detail
        # The Contexts the installed Host names as not opening, if it got so far.
        self.refused: frozenset[str] = frozenset()
        super().__init__(summary)


def _report(message: str) -> None:
    # Flushed: the installer and Host write to the same streams in between.
    print(message, file=sys.stderr, flush=True)


def _say(message: str) -> None:
    print(message, flush=True)


def _short(revision: str) -> str:
    return revision[:12]


async def _run_git_read(
    command: tuple[str, ...], limit_seconds: float
) -> subprocess.CompletedProcess[bytes]:
    # Leaving the block kills the process. It only reads, so nothing is lost.
    with anyio.fail_after(limit_seconds):
        return await anyio.run_process(command, check=False)


def _read_git(
    checkout: SourceCheckout,
    *arguments: str,
    limit_seconds: float = _LOCAL_GIT_READ_SECONDS,
) -> str | None:
    command = checkout.git_command(*arguments)
    try:
        completed = anyio.run(_run_git_read, command, limit_seconds)
    except TimeoutError:
        raise StepFailed(
            f"git {arguments[0]} did not answer within {limit_seconds:.0f} s",
            1,
            f"Command: {shlex.join(command)}",
        ) from None
    if completed.returncode != 0:
        return None
    return completed.stdout.decode().strip()


def _revision(checkout: SourceCheckout) -> str:
    revision = _read_git(checkout, "rev-parse", "HEAD")
    if revision is None:
        raise StepFailed(f"reading the commit of {checkout.root} failed", 1)
    return revision


def _upstream_matches(checkout: SourceCheckout, revision: str) -> bool:
    """Check the configured upstream without refreshing refs or changing HEAD."""
    branch = _read_git(checkout, "symbolic-ref", "--quiet", "HEAD")
    if branch is None or not branch.startswith("refs/heads/"):
        return False
    upstream = _read_git(
        checkout,
        "for-each-ref",
        "--format=%(upstream:remotename)%09%(upstream:remoteref)",
        branch,
    )
    if upstream is None or "\n" in upstream:
        return False
    remote, separator, ref = upstream.partition("\t")
    if not separator or not remote or not ref.startswith("refs/heads/"):
        return False
    merge_key = f"branch.{branch.removeprefix('refs/heads/')}.merge"
    if _read_git(checkout, "config", "--get-all", merge_key) != ref:
        return False
    published = _read_git(
        checkout,
        "ls-remote",
        "--exit-code",
        "--refs",
        "--",
        remote,
        ref,
        limit_seconds=_NETWORK_GIT_READ_SECONDS,
    )
    return published == f"{revision}\t{ref}"


def previous_version(checkout: SourceCheckout) -> str | None:
    """Return the commit the last confirmed switch left, if one is recorded."""

    return _read_git(
        checkout,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{PREVIOUS_VERSION_REF}^{{commit}}",
    )


def _run_step(command: tuple[str, ...], step: str) -> None:
    # Inherited output: a long installer shows its progress as it runs.
    completed = anyio.run(
        partial(
            anyio.run_process,
            command,
            check=False,
            stdin=None,
            stdout=None,
            stderr=None,
        )
    )
    if completed.returncode != 0:
        raise StepFailed(
            f"{step} exited with code {completed.returncode}",
            completed.returncode,
            f"Command: {shlex.join(command)}",
        )


def _log_tail(log_path: Path) -> str:
    with log_path.open("r", encoding="utf-8", errors="replace") as stream:
        tail = deque(stream, maxlen=_LOG_TAIL_LINES)
    return f"Host output ({log_path}):\n" + "".join(tail)


async def _wait_while_it_goes_on(
    process: Process, log_path: Path, patience: HostPatience
) -> bool:
    """Wait for the end of a Host that speaks or works; False if it stands still."""

    heard_at = patience.now()
    worked = 0.0
    with log_path.open("r", encoding="utf-8", errors="replace") as said:
        while process.returncode is None:
            with anyio.move_on_after(patience.look_seconds):
                await process.wait()
            lines = said.readlines()
            for line in lines:
                _, marked, progress = line.partition(UPGRADE_PROGRESS_MARK)
                if marked:
                    _say(progress.rstrip())
            work = patience.processor_seconds(process.pid)
            if lines or work - worked >= patience.work_seconds:
                heard_at = patience.now()
                worked = work
            elif patience.now() - heard_at >= patience.still_seconds:
                return False
    return True


async def _start_check_and_stop(
    launcher: Path, instance_root: Path, log_path: Path, patience: HostPatience
) -> None:
    host = f"the Host of {launcher}"
    with log_path.open("wb") as log:
        # The stdin pipe is a lifeline: the Host stops if this process ends.
        process = await anyio.open_process(
            [
                launcher.as_posix(),
                "--instance",
                instance_root.as_posix(),
                "start",
                "--no-open",
                "--stop-on-stdin-eof",
                "--check-and-stop",
                # Port 0: the system assigns a free port, so a listener on the
                # configured Dashboard port cannot fail the check.
                "--port",
                "0",
            ],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            went_on = await _wait_while_it_goes_on(process, log_path, patience)
        finally:
            with CancelScope(shield=True):
                if process.returncode is None and process.stdin is not None:
                    await process.stdin.aclose()
                    with anyio.move_on_after(_HOST_STOP_SECONDS):
                        await process.wait()
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    exit_code = process.returncode
    if exit_code != 0 and not went_on:
        raise StepFailed(
            f"{host} stood still for {patience.still_seconds:.0f} s and was stopped", 1
        )
    if exit_code is not None and exit_code != 0:
        raise StepFailed(
            f"{host} could not start and open every Context of this Instance "
            f"(exit code {exit_code})",
            exit_code,
        )


class _UnreadableContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    context_id: str
    reason: str


class _OpenReport(BaseModel):
    """What this version reads of the report of the version it installed."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    opened: tuple[str, ...]
    refused: tuple[_UnreadableContext, ...] = ()
    already_unreadable: tuple[_UnreadableContext, ...] = ()


def _open_report(log_path: Path) -> _OpenReport | None:
    """What a check reported, whatever its Host logged around it."""

    with log_path.open("r", encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                return _OpenReport.model_validate_json(line)
            except ValidationError:
                continue
    return None


def confirm_installed_host(
    checkout: SourceCheckout,
    instance_root: Path,
    *,
    patience: HostPatience = DEFAULT_HOST_PATIENCE,
) -> None:
    """Start the installed version's Host on the Instance, open every Context, stop.

    Its readiness follows the whole-Instance inspection, every registered store
    upgrade and the validation of every store; the check then opens every ready
    Context owner. One that was already unreadable before the switch does not fail
    the check; it is reported with its cause.
    """

    launcher = checkout.launcher
    if not os.access(launcher, os.X_OK):
        raise StepFailed(f"the installed launcher {launcher} is missing", 1)
    descriptor, log_name = tempfile.mkstemp(
        prefix="perdura-update-host-", suffix=".log"
    )
    os.close(descriptor)
    log_path = Path(log_name)
    try:
        anyio.run(_start_check_and_stop, launcher, instance_root, log_path, patience)
    except StepFailed as failure:
        failure.detail = _log_tail(log_path)
        report = _open_report(log_path)
        if report is not None:
            failure.refused = frozenset(item.context_id for item in report.refused)
        raise
    report = _open_report(log_path)
    log_path.unlink()
    if report is None:
        _report(
            "Warning: the installed Host did not report which Contexts it could open. "
            "One that was already unreadable before this command may stay unavailable."
        )
        return
    for context in report.already_unreadable:
        _report(
            f"Warning: Context {context.context_id} was already unreadable before "
            "this command and stays unavailable; its data was not changed. "
            f"Cause: {context.reason}"
        )


def _describe(failure: StepFailed) -> str:
    message = f"{failure.summary}."
    if failure.detail:
        message += f"\n{failure.detail}"
    return message


def _restore(
    checkout: SourceCheckout,
    instance_root: Path,
    *,
    reinstall: bool,
) -> bool:
    """Return the Instance and checkout to the snapshot's state; True when done."""

    snapshot_root = instance_upgrade_snapshot_root(instance_root)
    try:
        manifest = restore_upgrade_snapshot(instance_root)
        return_revision = manifest.return_revision
        if reinstall:
            if _revision(checkout) != return_revision:
                _run_step(
                    checkout.git_command("reset", "--keep", return_revision),
                    f"returning the checkout to {_short(return_revision)}",
                )
            _run_step(
                checkout.install_command(),
                f"reinstalling {_short(return_revision)}",
            )
            confirm_installed_host(checkout, instance_root)
    except StepFailed as failure:
        _report(
            f"Restoring failed: {_describe(failure)}\n"
            f"The snapshot is kept in {snapshot_root}. Resolve the reported "
            "problem, then run `perdura update --rollback` to finish restoring."
        )
        return False
    except (InstanceLockUnavailable, OSError) as error:
        _report(
            f"Restoring failed: {error}\nThe snapshot is kept in {snapshot_root}. "
            "Stop any Host on this Instance, then run `perdura update --rollback` "
            "to finish restoring."
        )
        return False
    # The stores are of the older format again, so nothing goes back to a backup
    # the failed version made of them.
    backup = read_upgrade_backup(instance_root)
    if backup is not None and backup.taken_at >= manifest.taken_at:
        discard_upgrade_backup(instance_root)
    discard_upgrade_snapshot(instance_root)
    if reinstall:
        _report(
            "Restored this Instance's stores from the snapshot taken before the "
            f"switch; {_short(return_revision)} is installed again and started on "
            "them. Start Perdura with: perdura start"
        )
    else:
        _report(f"Nothing was changed; {_short(return_revision)} remains installed.")
    return True


def _report_running(instance_root: Path, error: InstanceLockUnavailable) -> None:
    holder = error.diagnostic.current_holder
    running = "" if holder is None else f" (pid {holder.pid})"
    _report(
        f"Perdura is running on {instance_root}{running}. Stop it, then run "
        "this command again. Nothing was changed."
    )


def return_to_backup(checkout: SourceCheckout | None, *, instance_root: Path) -> int:
    """Restore the backup from before the last conversion, and its version.

    A backup taken by a direct start names no commit: the person installs the
    version then, and this command says which.
    """

    try:
        restore = restore_upgrade_backup(instance_root)
    except InstanceLockUnavailable as error:
        _report_running(instance_root, error)
        return 1
    except OSError as error:
        _report(
            f"Going back did not finish: {error}\nResolve that, then run `perdura "
            "update --rollback` again; it goes on from here."
        )
        return 1
    aside = set_aside_root(instance_root, restore)
    revision = restore.backup.return_revision
    if checkout is None or revision is None:
        finish_upgrade_restore(instance_root)
        _say(
            f"The Instance is as {described_version(restore.backup)} left it. What it "
            f"held until now is in {aside}.\nInstall that version before you start "
            "Perdura: the version installed now would convert the Instance again."
        )
        return 0
    return _return_checkout(checkout, instance_root, restore, revision, aside)


def _return_checkout(
    checkout: SourceCheckout,
    instance_root: Path,
    restore: UpgradeRestore,
    revision: str,
    aside: Path,
) -> int:
    """Bring the version back to its stores, which are back already.

    Its check does not decide whether that is done: the stores are the ones this
    version left, so a repeat would find the same again.
    """

    failed_check: StepFailed | None = None
    try:
        left = _revision(checkout)
        if left != revision:
            _run_step(
                checkout.git_command("reset", "--keep", revision),
                f"moving the checkout to {_short(revision)}",
            )
            _run_step(
                checkout.git_command("update-ref", PREVIOUS_VERSION_REF, left),
                "recording the previous version",
            )
        _run_step(checkout.install_command(), f"installing {_short(revision)}")
        try:
            confirm_installed_host(checkout, instance_root)
        except StepFailed as failure:
            failed_check = failure
    except (StepFailed, KeyboardInterrupt) as failure:
        described = (
            _describe(failure) if isinstance(failure, StepFailed) else "interrupted."
        )
        _report(
            f"The Instance is as {described_version(restore.backup)} left it, but "
            f"returning to {_short(revision)} did not finish: {described}\nRun "
            "`perdura update --rollback` again; it goes on from here."
        )
        return (
            failure.exit_code
            if isinstance(failure, StepFailed)
            else _INTERRUPTED_EXIT_CODE
        )
    finish_upgrade_restore(instance_root)
    _say(
        f"Rolled back to {_short(revision)} and to the Instance it left. What the "
        f"Instance held until now is in {aside}."
    )
    if failed_check is not None:
        damaged = {item.context_id: item for item in restore.backup.missing or ()}
        if not failed_check.refused or not failed_check.refused <= damaged.keys():
            _report(
                "The version and its Instance are back, but the check of them "
                f"failed: {_describe(failed_check)}"
            )
            if damaged:
                names = ", ".join(map(described_context, damaged.values()))
                _report(
                    "Already missing or unreadable before the conversion, which can "
                    f"keep that version from starting: {names}."
                )
            return failed_check.exit_code
        for context_id in sorted(failed_check.refused):
            _report(
                f"Warning: workspace {described_context(damaged[context_id])} was "
                "already damaged before the conversion and stays unavailable."
            )
    _say("Start Perdura with: perdura start")
    return 0


def _take_snapshot(instance_root: Path, start_revision: str) -> bool:
    try:
        anyio.run(
            partial(
                take_upgrade_snapshot, instance_root, return_revision=start_revision
            )
        )
    except InstanceLockUnavailable as error:
        _report_running(instance_root, error)
        return False
    _say(
        f"Saved a snapshot of this Instance's stores in {instance_upgrade_snapshot_root(instance_root)}."
    )
    return True


def _settle_backup(
    instance_root: Path, switch: VersionSwitch
) -> UpgradeBackupManifest | None:
    """End the snapshot of a confirmed switch; return the backup it led to, if any."""

    snapshot = read_upgrade_snapshot(instance_root)
    backup = read_upgrade_backup(instance_root)
    discard_upgrade_snapshot(instance_root)
    if backup is None:
        return None
    if snapshot is not None and backup.taken_at >= snapshot.taken_at:
        return backup
    # `--rollback` goes back one version at a time: first to the one this
    # update left, which reads the present stores, then to the backup.
    if switch is VersionSwitch.UPDATE:
        note_later_switch(instance_root)
    elif switch is VersionSwitch.ROLLBACK:
        forget_later_switch(instance_root)
    return None


def switch_source_version(
    checkout: SourceCheckout,
    *,
    instance_root: Path,
    switch: VersionSwitch,
    repair_installation: bool = False,
) -> int:
    """Run one update or rollback of the checkout for the selected Instance."""

    if read_upgrade_restore(instance_root) is not None:
        _report(
            "Going back to the backup of this Instance did not finish. Run "
            "`perdura update --rollback` to finish it. Nothing was changed."
        )
        return 1
    retained = read_upgrade_snapshot(instance_root)
    if retained is not None:
        if switch is VersionSwitch.ROLLBACK:
            _report(
                "An earlier update or rollback did not finish. Restoring its "
                f"snapshot and returning to {_short(retained.return_revision)}."
            )
            return 0 if _restore(checkout, instance_root, reinstall=True) else 1
        _report(
            "An earlier update or rollback did not finish; its snapshot is kept in "
            f"{instance_upgrade_snapshot_root(instance_root)}. Run "
            "`perdura update --rollback` to restore it and return to "
            f"{_short(retained.return_revision)}."
        )
        return 1
    try:
        start_revision = _revision(checkout)
        target_revision = (
            previous_version(checkout) if switch is VersionSwitch.ROLLBACK else None
        )
        already_current = (
            switch is VersionSwitch.UPDATE
            and not repair_installation
            and InstanceLock.observe(instance_lock_path(instance_root)).state
            is InstanceLockState.NOT_HELD
            and _upstream_matches(checkout, start_revision)
            and _revision(checkout) == start_revision
            and read_upgrade_snapshot(instance_root) is None
        )
    except StepFailed as failure:
        _report(f"The {switch} failed: {_describe(failure)}\nNothing was changed.")
        return failure.exit_code
    if switch is VersionSwitch.ROLLBACK:
        if target_revision is None:
            _report(
                "No previous version is recorded for this checkout; nothing was changed."
            )
            return 1
        if target_revision == start_revision:
            _say(
                "The checkout is already at the previous version; nothing was changed."
            )
            return 0
    if already_current:
        _say("The checkout is already current; nothing to reinstall.")
        return 0
    if not _take_snapshot(instance_root, start_revision):
        return 1
    installation_changed = False
    try:
        if switch is VersionSwitch.UPDATE:
            _run_step(checkout.pull_command(), "pulling the checkout")
        elif target_revision is not None:
            _run_step(
                checkout.git_command("reset", "--keep", target_revision),
                f"moving the checkout to {_short(target_revision)}",
            )
        reached_revision = _revision(checkout)
        if reached_revision == start_revision and not repair_installation:
            discard_upgrade_snapshot(instance_root)
            _say("The checkout is already current; nothing to reinstall.")
            return 0
        installation_changed = True
        _run_step(checkout.install_command(), f"installing {_short(reached_revision)}")
        confirm_installed_host(checkout, instance_root)
    except StepFailed as failure:
        _report(f"The {switch} failed: {_describe(failure)}")
        _report(f"Restoring the snapshot and returning to {_short(start_revision)}.")
        _restore(checkout, instance_root, reinstall=installation_changed)
        return failure.exit_code
    except KeyboardInterrupt:
        _report(
            f"The {switch} was interrupted. Restoring the snapshot and returning "
            f"to {_short(start_revision)}."
        )
        try:
            changed = installation_changed or _revision(checkout) != start_revision
        except StepFailed:
            # Unread, the commit may have moved; restoring then returns to it too.
            changed = True
        _restore(checkout, instance_root, reinstall=changed)
        return _INTERRUPTED_EXIT_CODE
    converted = _settle_backup(instance_root, switch)
    if reached_revision == start_revision:
        if converted is not None:
            forget_return_revision(instance_root, converted)
        _say(
            f"Reinstalled {_short(reached_revision)} and verified the Dashboard and Instance."
        )
        _say("Start Perdura with: perdura start")
        return 0
    _run_step(
        checkout.git_command("update-ref", PREVIOUS_VERSION_REF, start_revision),
        "recording the previous version",
    )
    verb = "Updated" if switch is VersionSwitch.UPDATE else "Rolled back"
    _say(
        f"{verb} from {_short(start_revision)} to {_short(reached_revision)}. "
        "It started on this Instance and opened every readable Context."
    )
    if converted is not None:
        _say(backup_announcement(instance_root, converted))
        mark_backup_announced(instance_root)
    else:
        _say(f"To return to {_short(start_revision)}: perdura update --rollback")
    _say("Start Perdura with: perdura start")
    return 0


__all__ = [
    "PREVIOUS_VERSION_REF",
    "SourceCheckout",
    "StepFailed",
    "VersionSwitch",
    "confirm_installed_host",
    "previous_version",
    "return_to_backup",
    "switch_source_version",
]
