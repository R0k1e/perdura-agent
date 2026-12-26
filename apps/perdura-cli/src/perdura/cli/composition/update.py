"""`perdura update`: check for a release and switch the installed version."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from perdura.bootstrap.http_server import installed_dashboard_issue
from perdura.cli.composition.status import resolve_cli_version
from perdura.cli.context import CliDependencies, cli_dependencies
from perdura.cli.version_switch import (
    SourceCheckout,
    VersionSwitch,
    return_to_backup,
    switch_source_version,
)
from perdura.contracts.update_surface import ProductSurfaceKind, ProductUpdateStatus
from perdura.infra.persistence.instance.store_layout import instance_superseded_root
from perdura.infra.persistence.instance.upgrade_backup import (
    conversion_is_due,
    described_gaps,
    described_size,
    described_time,
    described_version,
    later_switch_noted,
    read_upgrade_backup,
    read_upgrade_restore,
    remove_upgrade_data,
    retained_upgrade_data,
)
from perdura.infra.persistence.instance.upgrade_snapshot import read_upgrade_snapshot
from perdura.infra.update_surface import build_product_update_summary
from typer._click import exceptions as click_exceptions

if TYPE_CHECKING:
    from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary

UPDATE_CHECK_OPTION = typer.Option(
    False,
    "--check",
    help="Check current/latest versions and print the chosen upgrade path without executing it.",
)
UPDATE_YES_OPTION = typer.Option(
    False,
    "--yes",
    help="Execute the chosen upgrade path without an interactive confirmation prompt.",
)
UPDATE_ROLLBACK_OPTION = typer.Option(
    False,
    "--rollback",
    help="Return to the version before the last update. If that update converted this Instance, the backup from before it is restored and the present data is set aside. It also finishes a return or a restore that did not finish.",
)
UPDATE_REMOVE_BACKUP_OPTION = typer.Option(
    False,
    "--remove-backup",
    help="Remove the backup of this Instance from before its last conversion, and data a rollback set aside.",
)


@dataclass(frozen=True)
class CliUpdatePlan:
    label: str
    summary: str
    checkout: SourceCheckout


def build_cli_product_update_summary(
    *, current_backend_version: str
) -> ProductUpdateSummary:
    return build_product_update_summary(
        ProductSurfaceKind.CLI,
        current_backend_version=current_backend_version,
    )


def _discover_repo_root() -> Path | None:
    current_path = Path(__file__).resolve()
    for parent in current_path.parents:
        install_script = parent / "scripts" / "install.sh"
        package_manifest = parent / "packages" / "perdura" / "pyproject.toml"
        if install_script.is_file() and package_manifest.is_file():
            return parent
    return None


def _repo_checkout_update_plan() -> CliUpdatePlan | None:
    repo_root = _discover_repo_root()
    if repo_root is None:
        return None
    git_executable = shutil.which("git")
    bash_executable = shutil.which("bash")
    if git_executable is None or bash_executable is None:
        return None
    return CliUpdatePlan(
        label="repo-checkout",
        summary="Pull the tracked checkout and rerun the non-privileged installer, keeping a way back.",
        checkout=SourceCheckout(
            root=repo_root, git=git_executable, bash=bash_executable
        ),
    )


def resolve_cli_update_plan() -> CliUpdatePlan | None:
    return _repo_checkout_update_plan()


def _print_update_summary(
    summary: ProductUpdateSummary,
    plan: CliUpdatePlan | None,
    *,
    needs_repair: bool,
) -> None:
    print(f"Current version: {summary.current_product_version}")
    if summary.latest_product_version is not None:
        latest_version = summary.latest_product_version
    elif summary.status is ProductUpdateStatus.UNPUBLISHED:
        latest_version = "none"
    else:
        latest_version = "unknown"
    print(f"Latest version: {latest_version}")
    print(f"Status: {summary.status}")
    print(summary.detail)
    has_upgrade = summary.status is ProductUpdateStatus.AVAILABLE
    if not has_upgrade and not needs_repair:
        return
    if plan is None:
        print("Chosen path: guided-upgrade")
        return
    print(f"Chosen path: {plan.label}")
    pull_steps = (shlex.join(plan.checkout.pull_command()),) if has_upgrade else ()
    print(
        plan.summary
        if has_upgrade
        else "Repair the installed checkout at its current revision."
    )
    steps = (
        "For a change or repair, stop any running Host and snapshot this Instance's stores.",
        *pull_steps,
        shlex.join(plan.checkout.install_command()),
        "Start the installed version on this Instance and open every Context. If "
        "any step fails, restore the snapshot and reinstall the previous commit.",
    )
    for index, step in enumerate(steps, start=1):
        print(f"Step {index}: {step}")


def _print_guided_upgrade(plan: GuidedUpgradePlan) -> None:
    print(plan.title)
    print(plan.summary)
    for step in plan.steps:
        print(f"- {step}")
    if plan.primary_command is not None:
        print(f"Primary command: {plan.primary_command}")
    if plan.primary_url is not None:
        print(f"Docs: {plan.primary_url}")


def run_update(
    dependencies: CliDependencies,
    *,
    check_only: bool,
    yes: bool,
    rollback: bool,
    remove_backup: bool,
) -> int:
    if remove_backup:
        if rollback or check_only:
            print(
                "--remove-backup cannot be combined with --rollback or --check.",
                file=sys.stderr,
            )
            return 2
        return _run_remove_backup(dependencies.store_root, yes=yes)
    if rollback:
        return _run_rollback(dependencies, check_only=check_only, yes=yes)
    current_version = resolve_cli_version()
    summary = build_cli_product_update_summary(
        current_backend_version=current_version,
    )
    plan = resolve_cli_update_plan()
    issues = (
        ()
        if plan is None
        else tuple(
            issue
            for issue in (
                plan.checkout.installed_version_issue(summary.current_product_version),
                installed_dashboard_issue(),
            )
            if issue is not None
        )
    )
    _print_update_summary(summary, plan, needs_repair=bool(issues))
    for issue in issues:
        typer.echo(f"Local installation: {issue}")
    if check_only:
        if summary.status is ProductUpdateStatus.AVAILABLE:
            _print_guided_upgrade(summary.guided_upgrade)
        return int(summary.status is ProductUpdateStatus.UNKNOWN or bool(issues))
    pull_release = summary.status is ProductUpdateStatus.AVAILABLE
    if not pull_release and not issues:
        return int(summary.status is ProductUpdateStatus.UNKNOWN)
    if plan is None:
        _print_guided_upgrade(summary.guided_upgrade)
        return 1
    if not yes and not _confirmed("Execute this update path now?"):
        return 1
    return switch_source_version(
        plan.checkout,
        instance_root=dependencies.store_root,
        switch=VersionSwitch.UPDATE if pull_release else VersionSwitch.REPAIR,
        repair_installation=bool(issues),
    )


def _confirmed(question: str) -> bool:
    try:
        confirmed = sys.stdin.isatty() and typer.confirm(question, default=True)
    except click_exceptions.Abort:
        confirmed = False
    if not confirmed:
        print(
            json.dumps({"status": "cancelled", "code": "update_cancelled"}),
            file=sys.stderr,
        )
    return confirmed


def _run_return_to_backup(
    instance_root: Path, plan: CliUpdatePlan | None, *, yes: bool
) -> int | None:
    """Return to the backup, unless something else is the version before."""

    unfinished = read_upgrade_restore(instance_root)
    if unfinished is None:
        backup = read_upgrade_backup(instance_root)
        if (
            backup is None
            or read_upgrade_snapshot(instance_root) is not None
            or later_switch_noted(instance_root)
        ):
            return None
        gaps = described_gaps(instance_root, backup)
        print(
            f"This returns the Instance to what {described_version(backup)} left on "
            f"{described_time(backup)}: everything done since then is lost from it. "
            "The present stores and every workspace created since are set aside in "
            f"{instance_superseded_root(instance_root)}. Files in the other "
            "workspaces are not in the backup and stay as they are."
            + ("" if gaps is None else f" {gaps} What it lacks does not come back.")
        )
        if not yes and not _confirmed("Go back to the backup now?"):
            return 1
    return return_to_backup(
        None if plan is None else plan.checkout, instance_root=instance_root
    )


def _run_remove_backup(instance_root: Path, *, yes: bool) -> int:
    if (
        read_upgrade_restore(instance_root) is not None
        or read_upgrade_snapshot(instance_root) is not None
    ):
        print(
            "Going back or updating did not finish. Run `perdura update "
            "--rollback` to finish it first. Nothing was removed.",
            file=sys.stderr,
        )
        return 1
    retained = retained_upgrade_data(instance_root)
    if retained.backup is None and not retained.set_aside:
        print("There is no backup of this Instance.")
        return 0
    if retained.backup is not None and conversion_is_due(instance_root):
        print(
            "The Instance is not converted yet, so its backup is still needed. "
            "Start Perdura first. Nothing was removed.",
            file=sys.stderr,
        )
        return 1
    print(
        f"This removes {described_size(retained.size_bytes)}. The Instance can then "
        "no longer go back to a version before its last conversion."
    )
    if not yes and not _confirmed("Remove the backup now?"):
        return 1
    remove_upgrade_data(instance_root)
    print("Removed the backup.")
    return 0


def _run_rollback(dependencies: CliDependencies, *, check_only: bool, yes: bool) -> int:
    if check_only:
        print("--rollback cannot be combined with --check.", file=sys.stderr)
        return 2
    plan = resolve_cli_update_plan()
    returned = _run_return_to_backup(dependencies.store_root, plan, yes=yes)
    if returned is not None:
        return returned
    if plan is None:
        print(
            "Rollback switches a source checkout; this installation is not one.",
            file=sys.stderr,
        )
        return 1
    if not yes and not _confirmed("Return to the previous version now?"):
        return 1
    return switch_source_version(
        plan.checkout,
        instance_root=dependencies.store_root,
        switch=VersionSwitch.ROLLBACK,
    )


def update_command(
    context: typer.Context,
    check_only: bool = UPDATE_CHECK_OPTION,
    yes: bool = UPDATE_YES_OPTION,
    rollback: bool = UPDATE_ROLLBACK_OPTION,
    remove_backup: bool = UPDATE_REMOVE_BACKUP_OPTION,
) -> int:
    """Check for a newer Perdura release and execute a supported local upgrade path."""
    return run_update(
        cli_dependencies(context),
        check_only=check_only,
        yes=yes,
        rollback=rollback,
        remove_backup=remove_backup,
    )
