"""Behavior: `perdura update` and `--rollback` never leave an Instance without a way back.

A temporary source checkout stands in for the product: its installer selects
the committed launcher, and the old build's launcher runs this test's Perdura.
Each new build fails differently -- its Host exits before it is ready, its store
upgrade rewrites the stores and then raises, its Host starts but a Context
cannot open, or its installer fails -- and the update must restore the stores,
return to the old commit and start the old build on them. A working new build is confirmed and keeps its predecessor
recorded, which `--rollback` returns to on the current data, or to the backup
of the stores when the new build converted them.

A Context that was already unreadable before the update does not fail it and is
named with its cause; one that the new build makes unreadable does.
"""

from __future__ import annotations

import inspect
import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from functools import partial
from hashlib import sha256
from pathlib import Path

import anyio
import portalocker
import pytest
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import (
    host_subprocess_environment,
    subprocess_environment,
)
from perdura import __main__ as cli_entrypoint
from perdura.abi.execution.process_environment import PERDURA_DASHBOARD_PORT_ENV
from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary
from perdura.cli import version_switch
from perdura.cli.composition import update as cli_update
from perdura.cli.version_switch import PREVIOUS_VERSION_REF
from perdura.contracts.update_surface import ProductUpdateStatus
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    instance_upgrade_backup_root,
    instance_upgrade_snapshot_root,
)
from perdura.infra.persistence.instance.upgrade_backup import (
    described_limits,
    read_upgrade_backup,
    read_upgrade_restore,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_OBSERVATION_WINDOW_CEILING = 40
# Stores the released v0.1.4 wrote, which every later build upgrades.
_RELEASED = (
    Path(__file__).parents[4]
    / "packages/perdura/tests/fixtures/persisted/released_step_work_1/two_steps"
)
_GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")

_INSTALLER = """#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "$0")/.." && pwd)"
if [[ -f "$root/installer-fails" ]]; then
  echo "fixture installer failed" >&2
  exit 7
fi
mkdir -p "$root/.venv-production/bin"
install -m 0755 "$root/launcher" "$root/.venv-production/bin/perdura"
"""

_WORKING_LAUNCHER = f"""#!/usr/bin/env bash
exec {shlex.quote(sys.executable)} -m perdura "$@"
"""

_REFUSING_LAUNCHER = """#!/usr/bin/env bash
echo "fixture build cannot start" >&2
exit 3
"""

# A store upgrade that rewrites every store's revision and then raises: an old
# Runtime refuses the rewritten stores unless the snapshot restores them.
_FAILING_UPGRADE_LAUNCHER = f"""#!{sys.executable}
import sqlite3
from contextlib import closing

from perdura.infra.persistence.instance import store_readiness

async def rewrite_then_fail(instance_root, databases, **_options):
    for database in databases:
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("PRAGMA user_version = 2")
    (instance_root.parent / "stores-rewritten").touch()
    raise RuntimeError("fixture store upgrade failed after rewriting the stores")

store_readiness.run_message_log_generation_upgrades = rewrite_then_fail

from perdura.__main__ import main

raise SystemExit(main())
"""

# A Host that starts, but whose Context owners cannot open, as when a release
# no longer ships a definition an existing Context is pinned to.
_UNOPENABLE_CONTEXT_LAUNCHER = f"""#!{sys.executable}
from pathlib import Path

from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.abi.notice.message_definition import MessageScope

original_open = SQLiteMessageLog.open

async def refuse_to_open(cls, path, **kwargs):
    if kwargs.get("scope") is MessageScope.CONTEXT:
        (Path(path).parents[3] / "context-refused").touch()
        raise RuntimeError("fixture Context definitions are unavailable")
    return await original_open(path, **kwargs)

SQLiteMessageLog.open = classmethod(refuse_to_open)

from perdura.__main__ import main

raise SystemExit(main())
"""


def _damage_bytes(store: Path) -> None:
    store.write_bytes(b"not a store" * 99)


def _damage_record(store: Path) -> None:
    with closing(sqlite3.connect(store)) as connection, connection:
        changed = connection.execute(
            "UPDATE object SET body = '{}' WHERE kind = 'context'"
        )
        assert changed.rowcount


def _damage_unread_record(store: Path) -> None:
    """Damage of a row that opening the Context does not read."""

    with closing(sqlite3.connect(store)) as connection, connection:
        changed = connection.execute(
            "UPDATE object SET body = '{}' WHERE kind = 'endpoint'"
        )
        assert changed.rowcount


def _damage_released_record(store: Path) -> None:
    """The same damage in a store of v0.1.4, which keeps no rows."""

    with closing(sqlite3.connect(store)) as connection, connection:
        changed = connection.execute(
            "UPDATE actor_state_record SET payload_json = '{}' "
            "WHERE partition = 'context.communication_endpoint' "
            "OR partition = 'context.channel'"
        )
        assert changed.rowcount


def _remove(store: Path) -> None:
    store.unlink()


_DAMAGES = pytest.mark.parametrize("damage", [_damage_bytes, _damage_record, _remove])


def _damaging_launcher(damage: Callable[[Path], None]) -> str:
    """A new build that damages every Context store before its Host opens them."""

    return f"""#!{sys.executable}
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

{inspect.getsource(damage)}

instance = Path(sys.argv[sys.argv.index("--instance") + 1])
for store in instance.glob("contexts/*/domain.db"):
    {damage.__name__}(store)

from perdura.__main__ import main

raise SystemExit(main())
"""


class NewBuild(Enum):
    REFUSES_TO_START = "refuses-to-start"
    STORE_UPGRADE_FAILS = "store-upgrade-fails"
    CONTEXT_CANNOT_OPEN = "context-cannot-open"
    INSTALLER_FAILS = "installer-fails"


@dataclass(frozen=True)
class SourceFixture:
    checkout: Path
    publisher: Path
    instance: Path
    old_revision: str


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only local synthetic checkout and bare-publisher revisions are manipulated by this upgrade fixture; it invokes no environment or dependency manager.",
)
def _git(cwd: Path, *arguments: str) -> str:
    completed = anyio.run(
        partial(
            anyio.run_process,
            ("git", *_GIT_IDENTITY, *arguments),
            cwd=cwd,
            env=subprocess_environment(),
        )
    )
    return completed.stdout.decode().strip()


def _commit(work: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755)
    _git(work, "add", "--all")
    _git(work, "commit", "--quiet", "-m", message)
    _git(work, "push", "--quiet", "origin", "HEAD:main")
    return _git(work, "rev-parse", "HEAD")


def _run_perdura(
    instance: Path, *arguments: str, environment: dict[str, str] | None = None
) -> tuple[int, str, str]:
    async def run() -> tuple[int, str, str]:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            completed = await anyio.run_process(
                (
                    sys.executable,
                    "-m",
                    "perdura",
                    "--instance",
                    str(instance),
                    *arguments,
                ),
                env=subprocess_environment() if environment is None else environment,
                check=False,
            )
        return (
            completed.returncode,
            completed.stdout.decode(),
            completed.stderr.decode(),
        )

    return anyio.run(run)


def _stored_ceiling(instance: Path) -> int:
    returncode, stdout, stderr = _run_perdura(instance, "settings", "get")
    assert returncode == 0, stderr
    return int(json.loads(stdout)["observation_window_ceiling"])


def _store_revision(instance: Path) -> int:
    with sqlite3.connect(instance_message_log_path(instance)) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The command only reads the fixture checkout previous-version Git ref; no repository hook or dependency bootstrap is requested.",
)
def _recorded_previous_version(checkout: Path) -> str | None:
    completed = anyio.run(
        partial(
            anyio.run_process,
            ("git", "rev-parse", "--verify", "--quiet", PREVIOUS_VERSION_REF),
            cwd=checkout,
            env=subprocess_environment(),
            check=False,
        )
    )
    return completed.stdout.decode().strip() or None


def _build_source_template(root: Path) -> str:
    """An installed checkout, its publisher and an Instance that has started once."""

    origin = root / "origin.git"
    _git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
    publisher = root / "publisher"
    _git(root, "clone", "--quiet", str(origin), str(publisher))
    old_revision = _commit(
        publisher,
        {
            ".gitignore": ".venv-production/\n",
            "packages/perdura/pyproject.toml": "[project]\nname = 'perdura'\nversion = '1.0.0'\n",
            "scripts/install.sh": _INSTALLER,
            "launcher": _WORKING_LAUNCHER,
        },
        "Old build",
    )
    checkout = root / "checkout"
    _git(root, "clone", "--quiet", str(origin), str(checkout))
    anyio.run(
        partial(
            anyio.run_process,
            ("bash", str(checkout / "scripts/install.sh")),
            env=subprocess_environment(),
        )
    )

    instance = root / "instance"
    returncode, _stdout, stderr = _run_perdura(
        instance,
        "settings",
        "set",
        "--observation-window-ceiling",
        str(_OBSERVATION_WINDOW_CEILING),
    )
    assert returncode == 0, stderr
    # The first start creates the Personal Context, so every switch below has
    # a Context to open.
    returncode, stdout, stderr = _run_perdura(
        instance,
        "start",
        "--no-open",
        "--check-and-stop",
        environment=host_subprocess_environment(
            PERDURA_DASHBOARD_PORT=str(reserve_local_port())
        ),
    )
    assert returncode == 0, stderr
    assert json.loads(stdout.splitlines()[-1])["opened"]
    return old_revision


@pytest.fixture(scope="session")
def source_template(
    tmp_path_factory: pytest.TempPathFactory, testrun_uid: str
) -> tuple[Path, str]:
    """The template every worker of this run copies, built by the first to ask."""

    base = tmp_path_factory.getbasetemp()
    if base.name.startswith("popen-gw"):
        base = base.parent
    root = base / f"upgrade-template-{testrun_uid}"
    revision = root / "old-revision"
    with portalocker.Lock(
        f"{root}.lock", mode="a", timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    ):
        if not revision.is_file():
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir()
            revision.write_text(_build_source_template(root))
    return root, revision.read_text()


@pytest.fixture
def source_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_template: tuple[Path, str],
) -> SourceFixture:
    template, old_revision = source_template
    shutil.copytree(template, tmp_path, symlinks=True, dirs_exist_ok=True)
    publisher = tmp_path / "publisher"
    checkout = tmp_path / "checkout"
    for clone in (publisher, checkout):
        _git(clone, "remote", "set-url", "origin", str(tmp_path / "origin.git"))
    instance = tmp_path / "instance"
    monkeypatch.setenv(PERDURA_DASHBOARD_PORT_ENV, str(reserve_local_port()))
    monkeypatch.setattr(
        cli_update, "__file__", str(checkout / "apps/perdura-cli/app.py")
    )
    monkeypatch.setattr(cli_update, "resolve_cli_version", lambda: "1.0.0")
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: ProductUpdateSummary(
            current_product_version="1.0.0",
            current_backend_version="1.0.0",
            latest_product_version="2.0.0",
            status=ProductUpdateStatus.AVAILABLE,
            detail="A test update is available.",
            guided_upgrade=GuidedUpgradePlan(
                title="Upgrade manually",
                summary="Use the documented upgrade path.",
                steps=("Run the upgrade.",),
                primary_command=None,
                primary_url=None,
            ),
        ),
    )
    return SourceFixture(
        checkout=checkout,
        publisher=publisher,
        instance=instance,
        old_revision=old_revision,
    )


def _update(fixture: SourceFixture, *options: str) -> int:
    return cli_entrypoint.main(
        ["--instance", str(fixture.instance), "update", "--yes", *options]
    )


def _new_build_files(build: NewBuild) -> dict[str, str]:
    if build is NewBuild.REFUSES_TO_START:
        return {"launcher": _REFUSING_LAUNCHER}
    if build is NewBuild.STORE_UPGRADE_FAILS:
        return {"launcher": _FAILING_UPGRADE_LAUNCHER}
    if build is NewBuild.CONTEXT_CANNOT_OPEN:
        return {"launcher": _UNOPENABLE_CONTEXT_LAUNCHER}
    return {"installer-fails": ""}


@pytest.mark.parametrize("build", list(NewBuild), ids=lambda build: build.value)
def test_a_failed_upgrade_restores_the_stores_and_the_old_build(
    source_fixture: SourceFixture, build: NewBuild
) -> None:
    revision_before = _store_revision(source_fixture.instance)
    _commit(
        source_fixture.publisher, _new_build_files(build), f"New build {build.value}"
    )

    assert _update(source_fixture) != 0

    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    assert _store_revision(source_fixture.instance) == revision_before
    assert _stored_ceiling(source_fixture.instance) == _OBSERVATION_WINDOW_CEILING
    assert _recorded_previous_version(source_fixture.checkout) is None
    rewrote_stores = (source_fixture.instance.parent / "stores-rewritten").exists()
    assert rewrote_stores is (build is NewBuild.STORE_UPGRADE_FAILS)
    refused_context = (source_fixture.instance.parent / "context-refused").exists()
    assert refused_context is (build is NewBuild.CONTEXT_CANNOT_OPEN)


def _context_store(instance: Path) -> Path:
    (store,) = instance.glob("contexts/*/domain.db")
    return store


def _stored(store: Path) -> bytes | None:
    return store.read_bytes() if store.exists() else None


@_DAMAGES
def test_a_context_damaged_before_an_update_does_not_stop_it(
    source_fixture: SourceFixture,
    damage: Callable[[Path], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _context_store(source_fixture.instance)
    damage(store)
    before = _stored(store)
    new_revision = _commit(
        source_fixture.publisher,
        {"launcher": _WORKING_LAUNCHER + "# new build\n"},
        "New build",
    )

    assert _update(source_fixture) == 0

    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == new_revision
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    (warning,) = (
        line
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("Warning: Context ")
    )
    context_id = warning.split()[2]
    assert sha256(context_id.encode()).hexdigest() == store.parent.name
    assert warning.partition("Cause: ")[2]
    assert _stored(store) == before


@_DAMAGES
def test_a_context_the_update_damages_fails_it_and_is_restored(
    source_fixture: SourceFixture, damage: Callable[[Path], None]
) -> None:
    _commit(
        source_fixture.publisher, {"launcher": _damaging_launcher(damage)}, "New build"
    )

    assert _update(source_fixture) != 0

    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    returncode, stdout, stderr = _run_perdura(
        source_fixture.instance,
        "start",
        "--no-open",
        "--check-and-stop",
        "--port",
        "0",
        environment=host_subprocess_environment(),
    )
    assert returncode == 0, stderr
    report = json.loads(stdout.splitlines()[-1])
    assert report["opened"]
    assert not report["already_unreadable"]


def test_damage_from_before_does_not_hide_a_context_the_new_build_cannot_open(
    source_fixture: SourceFixture,
) -> None:
    """The new build refuses the Context for another reason than its damage."""

    _damage_unread_record(_context_store(source_fixture.instance))
    _commit(
        source_fixture.publisher,
        _new_build_files(NewBuild.CONTEXT_CANNOT_OPEN),
        "New build",
    )

    assert _update(source_fixture) != 0

    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    # The old build is confirmed on the restored store with its old damage.
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()


def _previous_format(instance: Path) -> None:
    """Stores the update upgrades: the ones the released v0.1.4 wrote.

    The Instance store and its one Context store are replaced by a released
    pair, so the upgrade runs on every store the new build opens.
    """

    database = instance / "_instance/db/domain.db"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{database}{suffix}").unlink(missing_ok=True)
    shutil.copy2(_RELEASED / "instance/_instance/db/domain.db", database)
    shutil.rmtree(instance / "contexts")
    shutil.copytree(_RELEASED / "instance/contexts", instance / "contexts")
    for context in (instance / "contexts").iterdir():
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (context / name).mkdir(exist_ok=True)


# The last upgrade step of the new build fails on every Context store.
_FAILING_CONTEXT_STEP_LAUNCHER = f"""#!{sys.executable}
from perdura.infra.persistence.context.layout import is_context_store_directory
from perdura.infra.persistence.message_log import generation_materialization

original_apply = generation_materialization.apply_generation_plan

def apply_then_fail(target, plan):
    if is_context_store_directory(target.parents[2], target.parent):
        raise ValueError("fixture upgrade step failed on a Context store")
    original_apply(target, plan)

generation_materialization.apply_generation_plan = apply_then_fail

from perdura.__main__ import main

raise SystemExit(main())
"""


def test_a_context_that_cannot_be_upgraded_because_of_earlier_damage_passes(
    source_fixture: SourceFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same failing step as below; only the earlier damage differs."""

    _previous_format(source_fixture.instance)
    store = _context_store(source_fixture.instance)
    _damage_released_record(store)
    before = _stored(store)
    new_revision = _commit(
        source_fixture.publisher,
        {"launcher": _FAILING_CONTEXT_STEP_LAUNCHER},
        "New build",
    )

    assert _update(source_fixture) == 0

    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == new_revision
    assert any(
        line.startswith("Warning: Context ")
        for line in capsys.readouterr().err.splitlines()
    )
    assert _stored(store) == before


def test_an_upgrade_step_that_fails_on_a_healthy_context_fails_the_update(
    source_fixture: SourceFixture,
) -> None:
    _previous_format(source_fixture.instance)
    _commit(
        source_fixture.publisher,
        {"launcher": _FAILING_CONTEXT_STEP_LAUNCHER},
        "New build",
    )

    assert _update(source_fixture) != 0

    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    # The old build upgraded the restored store and confirmed it. Nothing goes
    # back to what the failed build made its backup of.
    assert not instance_upgrade_backup_root(source_fixture.instance).exists()
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    with closing(sqlite3.connect(_context_store(source_fixture.instance))) as store:
        (revision,) = store.execute("PRAGMA user_version").fetchone()
    assert revision == PERSISTENCE_FORMAT_REVISION


def test_a_confirmed_upgrade_drops_its_snapshot_and_rollback_returns(
    source_fixture: SourceFixture,
) -> None:
    new_revision = _commit(
        source_fixture.publisher,
        {"launcher": _WORKING_LAUNCHER + "# new build\n"},
        "New build",
    )

    assert _update(source_fixture) == 0

    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == new_revision
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    assert (
        _recorded_previous_version(source_fixture.checkout)
        == source_fixture.old_revision
    )
    assert _stored_ceiling(source_fixture.instance) == _OBSERVATION_WINDOW_CEILING

    assert _update(source_fixture, "--rollback") == 0

    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    assert _recorded_previous_version(source_fixture.checkout) == new_revision
    assert _stored_ceiling(source_fixture.instance) == _OBSERVATION_WINDOW_CEILING


def test_current_upstream_skips_snapshot_and_installer(
    source_fixture: SourceFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_update, "installed_dashboard_issue", lambda: None)
    launcher = source_fixture.checkout / ".venv-production/bin/perdura"
    launcher.write_text("# Installed launcher identity\n", encoding="utf-8")

    async def snapshot_is_unneeded(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A confirmed no-op must not take an Instance snapshot.")

    monkeypatch.setattr(version_switch, "take_upgrade_snapshot", snapshot_is_unneeded)

    assert _update(source_fixture) == 0
    assert "already current; nothing to reinstall" in capsys.readouterr().out
    assert launcher.read_text(encoding="utf-8") == "# Installed launcher identity\n"
    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert _recorded_previous_version(source_fixture.checkout) is None


def test_an_update_ends_when_the_git_server_does_not_answer(
    source_fixture: SourceFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    git = shutil.which("git")
    assert git is not None
    silent = tmp_path / "silent-server" / "git"
    silent.parent.mkdir()
    silent.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" ls-remote "*) trap "" TERM; exec sleep 600 ;; esac\n'
        f'exec {shlex.quote(git)} "$@"\n'
    )
    silent.chmod(0o755)
    monkeypatch.setenv("PATH", f"{silent.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cli_update, "installed_dashboard_issue", lambda: None)
    fail_after = anyio.fail_after
    limits: list[float] = []

    def end_a_network_read_early(limit: float):
        limits.append(limit)
        return fail_after(0.5 if limit > limits[0] else limit)

    monkeypatch.setattr(anyio, "fail_after", end_a_network_read_early)
    returncode = _update(source_fixture)
    monkeypatch.setattr(anyio, "fail_after", fail_after)

    assert returncode == 1
    reported = capsys.readouterr().err
    assert f"git ls-remote did not answer within {max(limits):.0f} s" in reported
    assert "Nothing was changed." in reported
    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()


def test_a_stale_dashboard_is_reinstalled_at_the_same_revision(
    source_fixture: SourceFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revision = _commit(
        source_fixture.publisher,
        {"launcher": _WORKING_LAUNCHER + "# new build\n"},
        "New build",
    )
    assert _update(source_fixture) == 0

    launcher = source_fixture.checkout / ".venv-production/bin/perdura"
    launcher.unlink()
    summary = cli_update.build_cli_product_update_summary(
        current_backend_version="1.0.0"
    )
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: summary.model_copy(
            update={"status": ProductUpdateStatus.UP_TO_DATE}
        ),
    )
    monkeypatch.setattr(
        cli_update, "installed_dashboard_issue", lambda: "Dashboard contract mismatch"
    )

    assert _update(source_fixture, "--check") == 1
    assert not launcher.exists()
    assert _update(source_fixture) == 0
    assert launcher.exists()
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == revision
    assert (
        _recorded_previous_version(source_fixture.checkout)
        == source_fixture.old_revision
    )
    assert _stored_ceiling(source_fixture.instance) == _OBSERVATION_WINDOW_CEILING
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()


def test_a_stale_installed_version_is_reinstalled_at_the_same_revision(
    source_fixture: SourceFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    revision = _git(source_fixture.checkout, "rev-parse", "HEAD")
    launcher = source_fixture.checkout / ".venv-production/bin/perdura"
    launcher.write_text(_REFUSING_LAUNCHER, encoding="utf-8")
    summary = cli_update.build_cli_product_update_summary(
        current_backend_version="1.0.0"
    )
    monkeypatch.setattr(
        cli_update,
        "build_cli_product_update_summary",
        lambda **_kwargs: summary.model_copy(
            update={
                "current_product_version": "0.9.0",
                "latest_product_version": "2.0.0",
                "status": ProductUpdateStatus.AVAILABLE,
            }
        ),
    )
    monkeypatch.setattr(cli_update, "installed_dashboard_issue", lambda: None)

    assert _update(source_fixture, "--check") == 1
    assert "the source checkout declares 1.0.0" in capsys.readouterr().out
    assert launcher.read_text(encoding="utf-8") == _REFUSING_LAUNCHER
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()

    assert _update(source_fixture) == 0
    assert launcher.read_text(encoding="utf-8") == _WORKING_LAUNCHER
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == revision
    assert _recorded_previous_version(source_fixture.checkout) is None
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()


def test_a_listener_on_the_configured_port_does_not_fail_the_update_check(
    source_fixture: SourceFixture,
) -> None:
    new_revision = _commit(
        source_fixture.publisher,
        {"launcher": _WORKING_LAUNCHER + "# new build\n"},
        "New build",
    )
    configured_port = int(os.environ[PERDURA_DASHBOARD_PORT_ENV])

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", configured_port))
        listener.listen()
        assert _update(source_fixture) == 0

    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == new_revision
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    assert (
        _recorded_previous_version(source_fixture.checkout)
        == source_fixture.old_revision
    )


def test_an_update_waits_for_a_stopped_host_and_a_rollback_for_a_record(
    source_fixture: SourceFixture,
) -> None:
    _commit(source_fixture.publisher, {"launcher": _REFUSING_LAUNCHER}, "New build")
    holder = InstanceLockHolder(
        pid=os.getpid(), started_at=time.time(), runtime_id="running-host"
    )
    with InstanceLock(path=instance_lock_path(source_fixture.instance), holder=holder):
        assert _update(source_fixture) != 0
    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()

    assert _update(source_fixture, "--rollback") != 0
    assert (
        _git(source_fixture.checkout, "rev-parse", "HEAD")
        == source_fixture.old_revision
    )
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()


# A build that reads only the format of v0.1.4, as v0.1.4 does: it confirms an
# Instance whose stores all have it and refuses any other.
_RELEASED_BUILD_LAUNCHER = f"""#!{sys.executable}
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

instance = Path(sys.argv[sys.argv.index("--instance") + 1])
stores = [instance / "_instance/db/domain.db", *instance.glob("contexts/*/domain.db")]
for store in stores:
    with closing(sqlite3.connect(store)) as connection:
        if connection.execute("PRAGMA user_version").fetchone() != (1,):
            sys.exit("fixture build does not know this format")
verdict = instance.parent / "check-verdict"
if verdict.is_file():
    print(verdict.read_text())
    sys.exit(1)
"""


def _revisions(instance: Path) -> set[int]:
    revisions = set()
    for store in (
        instance_message_log_path(instance),
        *instance.glob("contexts/*/domain.db"),
    ):
        with closing(sqlite3.connect(store)) as connection:
            revisions.add(connection.execute("PRAGMA user_version").fetchone()[0])
    return revisions


def _released_checkout(fixture: SourceFixture) -> str:
    """A checkout of a build that knows the older format only, on its stores."""

    _previous_format(fixture.instance)
    revision = _commit(
        fixture.publisher, {"launcher": _RELEASED_BUILD_LAUNCHER}, "Released build"
    )
    _git(fixture.checkout, "pull", "--quiet", "--ff-only")
    _install(fixture.checkout)
    return revision


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixture installer only copies the synthetic launcher into the fixture checkout.",
)
def _install(checkout: Path) -> None:
    anyio.run(
        partial(
            anyio.run_process,
            ("bash", str(checkout / "scripts/install.sh")),
            env=subprocess_environment(),
        )
    )


def _backup(fixture: SourceFixture) -> Path:
    return instance_upgrade_backup_root(fixture.instance)


def _retained(fixture: SourceFixture) -> dict[str, object] | None:
    returncode, stdout, stderr = _run_perdura(fixture.instance, "status", "--json")
    assert returncode == 0, stderr
    return json.loads(stdout)["upgrade_backup"]


def test_an_update_that_converts_keeps_a_backup_and_goes_back_to_it(
    source_fixture: SourceFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    released = _released_checkout(source_fixture)
    converting = _commit(
        source_fixture.publisher, {"launcher": _WORKING_LAUNCHER}, "Converting build"
    )
    assert _update(source_fixture) == 0
    assert _revisions(source_fixture.instance) == {PERSISTENCE_FORMAT_REVISION}
    assert not instance_upgrade_snapshot_root(source_fixture.instance).exists()
    said = capsys.readouterr().out
    assert str(_backup(source_fixture)) in said
    assert "converting this Instance: store 1 of " in said
    retained = _retained(source_fixture)
    assert retained is not None
    assert retained["directory"] == str(_backup(source_fixture))

    # A later version converts nothing: going back passes it first.
    later = _commit(
        source_fixture.publisher,
        {"launcher": _WORKING_LAUNCHER + "# later\n"},
        "Later build",
    )
    assert _update(source_fixture) == 0
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == later
    assert _update(source_fixture, "--rollback") == 0
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == converting
    assert _revisions(source_fixture.instance) == {PERSISTENCE_FORMAT_REVISION}
    assert _backup(source_fixture).exists()

    # Without a terminal nothing is given up unless the option says so.
    refused = cli_entrypoint.main(
        ["--instance", str(source_fixture.instance), "update", "--rollback"]
    )
    assert refused != 0
    assert _revisions(source_fixture.instance) == {PERSISTENCE_FORMAT_REVISION}

    assert _update(source_fixture, "--rollback") == 0
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == released
    assert _revisions(source_fixture.instance) == {1}
    assert not _backup(source_fixture).exists()
    assert _recorded_previous_version(source_fixture.checkout) == converting


def test_going_back_is_finished_after_its_installer_failed(
    source_fixture: SourceFixture,
) -> None:
    released = _released_checkout(source_fixture)
    _commit(
        source_fixture.publisher, {"launcher": _WORKING_LAUNCHER}, "Converting build"
    )
    assert _update(source_fixture) == 0
    broken = source_fixture.checkout / "installer-fails"
    broken.touch()

    assert _update(source_fixture, "--rollback") != 0
    assert _revisions(source_fixture.instance) == {1}
    assert _update(source_fixture) != 0
    assert _update(source_fixture, "--remove-backup") != 0

    broken.unlink()
    assert _update(source_fixture, "--rollback") == 0
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == released
    assert _revisions(source_fixture.instance) == {1}
    assert source_fixture.checkout.joinpath(
        ".venv-production/bin/perdura"
    ).read_text() == (_RELEASED_BUILD_LAUNCHER)


def _refusal(context_id: str) -> str:
    """The report with which v0.1.4 ends a check that could not open a Context."""

    return json.dumps(
        {
            "schema_version": 1,
            "opened": [],
            "refused": [{"context_id": context_id, "reason": "fixture refusal"}],
        }
    )


def _converted_with_a_lost_context(fixture: SourceFixture) -> tuple[str, str]:
    """An update that converted; the released commit and the Context it lacked."""

    released = _released_checkout(fixture)
    _remove(_context_store(fixture.instance))
    _commit(fixture.publisher, {"launcher": _WORKING_LAUNCHER}, "Converting build")
    assert _update(fixture) == 0
    backup = read_upgrade_backup(fixture.instance)
    assert backup is not None
    assert backup.missing is not None
    (lost,) = backup.missing
    return released, lost.context_id


def test_going_back_ends_with_a_context_damaged_before_the_conversion(
    source_fixture: SourceFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    released, lost = _converted_with_a_lost_context(source_fixture)
    (source_fixture.instance.parent / "check-verdict").write_text(_refusal(lost))
    capsys.readouterr()

    assert _update(source_fixture, "--rollback") == 0

    assert lost in capsys.readouterr().err
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == released
    assert _revisions(source_fixture.instance) == {1}
    assert read_upgrade_restore(source_fixture.instance) is None


@pytest.mark.parametrize("verdict", [_refusal("another-context"), "fixture refusal"])
def test_going_back_ends_and_names_a_failure_that_is_not_the_known_damage(
    source_fixture: SourceFixture, capsys: pytest.CaptureFixture[str], verdict: str
) -> None:
    released, lost = _converted_with_a_lost_context(source_fixture)
    (source_fixture.instance.parent / "check-verdict").write_text(verdict)
    capsys.readouterr()

    assert _update(source_fixture, "--rollback") != 0

    said = capsys.readouterr().err
    assert "fixture refusal" in said
    # v0.1.4 does not start at all without a store, and names no Context then.
    assert lost in said
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == released
    assert _revisions(source_fixture.instance) == {1}
    # Nothing is left to finish, so nothing refuses the next command.
    assert read_upgrade_restore(source_fixture.instance) is None


def _start_and_stop(
    fixture: SourceFixture, *, until: bytes = b"ApplicationServices ready"
) -> str:
    """One ordinary `perdura start`, stopped once it says ``until``."""

    async def run() -> str:
        said = b""
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            process = await anyio.open_process(
                (
                    sys.executable,
                    "-m",
                    "perdura",
                    "--instance",
                    str(fixture.instance),
                    "start",
                    "--no-open",
                    "--stop-on-stdin-eof",
                    "--port",
                    "0",
                ),
                env=host_subprocess_environment(),
                stderr=subprocess.STDOUT,
            )
            assert process.stdin is not None
            assert process.stdout is not None
            async for chunk in process.stdout:
                said += chunk
                if until in said:
                    await process.stdin.aclose()
            await process.wait()
        assert process.returncode == 0, said.decode()
        return said.decode()

    return anyio.run(run)


def test_a_start_that_converts_says_so_and_then_gives_the_link(
    source_fixture: SourceFixture,
) -> None:
    _previous_format(source_fixture.instance)

    said = _start_and_stop(source_fixture, until=b"#code=")
    steps = [
        said.index("backing this Instance up before it is converted"),
        said.index("converting this Instance: store 1 of "),
        said.index("ApplicationServices ready"),
        said.index("/dashboard/ui#code="),
    ]
    assert steps == sorted(steps)

    again = _start_and_stop(source_fixture, until=b"#code=")
    assert "this Instance up before" not in again
    assert "converting this Instance" not in again


def test_a_direct_start_tells_once_of_its_backup_and_a_person_removes_it(
    source_fixture: SourceFixture,
) -> None:
    _previous_format(source_fixture.instance)
    revision = _git(source_fixture.checkout, "rev-parse", "HEAD")

    assert _start_and_stop(source_fixture).count(str(_backup(source_fixture))) == 1
    assert str(_backup(source_fixture)) not in _start_and_stop(source_fixture)

    # It knows no commit: the stores go back and the checkout stays.
    assert _update(source_fixture, "--rollback") == 0
    assert _revisions(source_fixture.instance) == {1}
    assert _git(source_fixture.checkout, "rev-parse", "HEAD") == revision
    retained = _retained(source_fixture)
    assert retained is not None
    assert retained["directory"] is None
    assert retained["set_aside"]

    _start_and_stop(source_fixture)
    assert _backup(source_fixture).exists()
    assert _update(source_fixture, "--remove-backup") == 0
    assert _retained(source_fixture) is None
    assert _revisions(source_fixture.instance) == {PERSISTENCE_FORMAT_REVISION}


def test_a_person_reads_what_the_backup_lacks(
    source_fixture: SourceFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    _previous_format(source_fixture.instance)
    context = next((source_fixture.instance / "contexts").glob("*/domain.db")).parent
    secrets = source_fixture.instance / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "keyring_index.json").write_text('["LEDGER_TOKEN"]')
    closed = context / "python-values/closed"
    closed.mkdir(parents=True)
    closed.chmod(0)
    try:
        said = _start_and_stop(source_fixture)
        backup = read_upgrade_backup(source_fixture.instance)
        assert backup is not None
        limits = described_limits(source_fixture.instance, backup)
        assert limits is not None
        assert "keyring" in limits
        assert str(_backup(source_fixture) / "manifest.json") in limits
        assert limits in said
        retained = _retained(source_fixture)
        assert retained is not None
        assert retained["left_out"] == [
            closed.relative_to(source_fixture.instance).as_posix()
        ]
        assert retained["missing_contexts"] == []
        assert retained["secrets_in_keyring"] is True
        returncode, shown, stderr = _run_perdura(source_fixture.instance, "status")
        assert returncode == 0, stderr
        assert limits in shown

        capsys.readouterr()
        assert _update(source_fixture, "--rollback") == 0
        assert limits in capsys.readouterr().out
    finally:
        closed.chmod(0o700)
    assert _revisions(source_fixture.instance) == {1}
