"""Package roots and process scratch are Instance-owned, seen from the CLI.

Real `perdura` processes on a temporary Instance with a temporary TMPDIR:
a command killed with SIGKILL leaves no package root behind, an entry a live
Host holds survives another process's open and is reclaimed only after that
Host is gone, an entry whose bytes no longer match its digest is never
loaded, and a command that exits normally leaves no scratch directory behind.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import psutil
import pytest
from helpers.queued_inference import reserve_local_port
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import (
    host_subprocess_environment,
    subprocess_environment,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import PLUGIN_PACKAGES_AREA
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.infra.runtime.process_scratch import PROCESS_SCRATCH_AREA

pytestmark = pytest.mark.contract_family("cli.public")

# A directory under this prefix in the process temporary directory is process
# scratch a killed process can never clean up, and one a process that exited
# normally failed to remove.
_PROCESS_SCRATCH_PREFIX = "perdura-"
_STAGING_PREFIX = "staging-"
_API_KEY_ENV = "PACKAGE_ROOT_TEST_API_KEY"  # pragma: allowlist secret
_HOST_READY_LINE = "[api] resident ApplicationServices ready"
# The longest a kill waits for a start-up to publish a package root; a start-up
# with nothing left to publish is killed at this point instead.
_KILL_AFTER_SECONDS = 5.0
_KILLS = 3
_POLL_SECONDS = 0.01


def _builtin_packages_by_digest() -> dict[str, CanonicalPluginPackage]:
    return {
        str(package.content_digest): package
        for package in canonical_builtin_plugin_packages()
    }


def _scratch_left_in(temporary: Path) -> list[str]:
    return sorted(
        child.name
        for child in temporary.iterdir()
        if child.is_dir() and child.name.startswith(_PROCESS_SCRATCH_PREFIX)
    )


def _scratch_leases(instance: Path) -> list[str]:
    root = instance_cache_root(instance) / PROCESS_SCRATCH_AREA
    if not root.is_dir():
        return []
    return sorted(child.name for child in root.iterdir() if child.is_dir())


def _store(instance: Path) -> Path:
    return instance_cache_root(instance) / PLUGIN_PACKAGES_AREA


def _store_entries(instance: Path) -> dict[str, Path]:
    store = _store(instance)
    if not store.is_dir():
        return {}
    return {
        child.name: child
        for child in store.iterdir()
        if child.is_dir() and not child.name.startswith(_STAGING_PREFIX)
    }


def _store_staging(instance: Path) -> list[str]:
    store = _store(instance)
    if not store.is_dir():
        return []
    return sorted(
        child.name
        for child in store.iterdir()
        if child.name.startswith(_STAGING_PREFIX)
    )


def _entry_files(entry: Path) -> dict[str, bytes]:
    return {
        path.relative_to(entry).as_posix(): path.read_bytes()
        for path in entry.rglob("*")
        if path.is_file()
    }


def _canonical_files(package: CanonicalPluginPackage) -> dict[str, bytes]:
    contents = read_plugin_package_contents(
        package.content, expected_digest=package.content_digest
    )
    return dict(contents.entries)


def _assert_entries_hold_their_digests(
    entries: dict[str, Path], builtins: dict[str, CanonicalPluginPackage]
) -> None:
    for digest, entry in entries.items():
        assert digest in builtins, f"store entry is not a Builtin digest: {digest}"
        assert _entry_files(entry) == _canonical_files(builtins[digest]), digest


def _make_writable(entry: Path) -> None:
    for path in (entry, *entry.rglob("*")):
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IWUSR)


def _tamper(entry: Path) -> None:
    _make_writable(entry)
    manifest = entry / "plugin.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")


def _cli(instance: Path, *args: str) -> list[str]:
    return [sys.executable, "-m", "perdura", "--instance", str(instance), *args]


def _environment(temporary: Path) -> dict[str, str]:
    return subprocess_environment(TMPDIR=str(temporary), **{_API_KEY_ENV: "sk-test"})


def _provider_set(instance: Path) -> list[str]:
    return _cli(
        instance,
        "provider",
        "set",
        "--protocol",
        "openai",
        "--model",
        "gpt-test",
        "--api-key-env",
        _API_KEY_ENV,
    )


def _run(command: list[str], temporary: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        env=_environment(temporary),
        capture_output=True,
        text=True,
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
        check=False,
    )


def _something_new_appeared(
    instance: Path, temporary: Path, before: frozenset[str]
) -> bool:
    store = _store(instance)
    store_names = (
        frozenset(child.name for child in store.iterdir())
        if store.is_dir()
        else frozenset()
    )
    return bool(_scratch_left_in(temporary)) or bool(store_names - before)


def _kill_during_start_up(command: list[str], instance: Path, temporary: Path) -> None:
    store = _store(instance)
    before = (
        frozenset(child.name for child in store.iterdir())
        if store.is_dir()
        else frozenset()
    )
    process = subprocess.Popen(
        command,
        env=_environment(temporary),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        started = time.monotonic()
        while (
            process.poll() is None
            and time.monotonic() - started < _KILL_AFTER_SECONDS
            and not _something_new_appeared(instance, temporary, before)
        ):
            time.sleep(_POLL_SECONDS)
    finally:
        if process.poll() is None:
            os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


@contextmanager
def _running_host(instance: Path, temporary: Path) -> Iterator[subprocess.Popen[str]]:
    port = reserve_local_port()
    process = subprocess.Popen(
        _cli(instance, "start", "--no-open", "--port", str(port)),
        env=host_subprocess_environment(TMPDIR=str(temporary)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        lines: list[str] = []
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line)
            if _HOST_READY_LINE in line:
                break
        else:
            raise AssertionError("perdura start did not become ready in budget")
        if not lines or _HOST_READY_LINE not in lines[-1]:
            raise AssertionError(
                f"perdura start exited before readiness; output={''.join(lines)[-4000:]!r}"
            )
        yield process
    finally:
        # The Host is `perdura start`'s child. The supervisor goes first, so
        # nothing starts the killed Host again.
        host = read_instance_lock_holder(instance_lock_path(instance))
        if process.poll() is None:
            os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        if host is not None:
            with suppress(psutil.NoSuchProcess):
                killed = psutil.Process(host.pid)
                killed.kill()
                killed.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        if process.stdout is not None:
            process.stdout.close()


@pytest.fixture
def temporary() -> Iterator[Path]:
    """A process temporary directory short enough for a Host's socket addresses.

    A Host allocates Unix socket addresses under TMPDIR, whose length the
    platform bounds, so the directory sits directly under this test process's
    own (already short) temporary root rather than under `tmp_path`.
    """

    root = Path(tempfile.mkdtemp(prefix="pkr", dir=tempfile.gettempdir()))
    try:
        yield root
    finally:
        _make_writable(root)
        shutil.rmtree(root, ignore_errors=True)


def test_a_killed_provider_set_leaves_no_package_root_behind(
    tmp_path: Path, temporary: Path
) -> None:
    instance = tmp_path / "instance"
    builtins = _builtin_packages_by_digest()

    for _ in range(_KILLS):
        _kill_during_start_up(_provider_set(instance), instance, temporary)
    completed = _run(_provider_set(instance), temporary)

    assert completed.returncode == 0, completed.stderr[-4000:]
    assert _scratch_left_in(temporary) == []
    assert _scratch_leases(instance) == []
    assert _store_staging(instance) == []
    entries = _store_entries(instance)
    assert entries
    _assert_entries_hold_their_digests(entries, builtins)


def test_a_provider_command_on_an_absent_instance_keeps_the_next_start_valid(
    tmp_path: Path, temporary: Path
) -> None:
    instance = tmp_path / "instance"
    builtins = _builtin_packages_by_digest()

    listed = _run(_cli(instance, "provider", "list"), temporary)
    entries_after_list = _store_entries(instance)
    configured = _run(_provider_set(instance), temporary)
    settings = _run(_cli(instance, "settings", "get"), temporary)

    assert listed.returncode == 0, listed.stderr[-4000:]
    assert entries_after_list
    _assert_entries_hold_their_digests(entries_after_list, builtins)
    assert configured.returncode == 0, configured.stderr[-4000:]
    assert settings.returncode == 0, settings.stderr[-4000:]


def test_an_entry_a_live_host_holds_is_never_reclaimed(
    tmp_path: Path, temporary: Path
) -> None:
    instance = tmp_path / "instance"
    builtins = _builtin_packages_by_digest()

    with _running_host(instance, temporary):
        held = _store_entries(instance)
        host_leases = _scratch_leases(instance)
        listed = _run(_cli(instance, "provider", "list"), temporary)
        after_other_open = _store_entries(instance)
        leases_after_other_open = _scratch_leases(instance)

        assert host_leases
        assert leases_after_other_open == host_leases

        assert set(builtins) <= set(held)
        assert listed.returncode == 0, listed.stderr[-4000:]
        assert set(held) <= set(after_other_open)
        _assert_entries_hold_their_digests(after_other_open, builtins)

    # provider set opens both the package root store and the scratch root.
    relisted = _run(_provider_set(instance), temporary)
    after_host_killed = _store_entries(instance)

    assert relisted.returncode == 0, relisted.stderr[-4000:]
    assert after_host_killed
    assert set(after_host_killed) < set(held)
    _assert_entries_hold_their_digests(after_host_killed, builtins)
    assert _store_staging(instance) == []
    assert _scratch_left_in(temporary) == []
    assert _scratch_leases(instance) == []


def test_a_tampered_entry_is_never_loaded(tmp_path: Path, temporary: Path) -> None:
    instance = tmp_path / "instance"
    builtins = _builtin_packages_by_digest()

    first = _run(_provider_set(instance), temporary)
    assert first.returncode == 0, first.stderr[-4000:]
    published = _store_entries(instance)
    assert published
    unheld_digest, unheld_entry = sorted(published.items())[0]
    _tamper(unheld_entry)
    repaired = _run(_provider_set(instance), temporary)

    assert repaired.returncode == 0, repaired.stderr[-4000:]
    assert _entry_files(unheld_entry) == _canonical_files(builtins[unheld_digest])

    with _running_host(instance, temporary):
        _tamper(unheld_entry)
        refused = _run(_cli(instance, "provider", "list"), temporary)

        assert refused.returncode != 0
        assert unheld_digest in refused.stdout + refused.stderr
        assert _entry_files(unheld_entry) != _canonical_files(builtins[unheld_digest])


def test_a_provider_command_that_exits_normally_leaves_no_scratch(
    tmp_path: Path, temporary: Path
) -> None:
    instance = tmp_path / "instance"

    configured = _run(_provider_set(instance), temporary)
    listed = _run(_cli(instance, "provider", "list"), temporary)

    assert configured.returncode == 0, configured.stderr[-4000:]
    assert listed.returncode == 0, listed.stderr[-4000:]
    assert _scratch_left_in(temporary) == []
    assert _scratch_leases(instance) == []


def test_deleting_the_cache_root_while_no_host_runs_loses_no_state(
    tmp_path: Path, temporary: Path
) -> None:
    instance = tmp_path / "instance"
    builtins = _builtin_packages_by_digest()
    configured = _run(_provider_set(instance), temporary)
    with _running_host(instance, temporary):
        pass
    providers_before = _run(_cli(instance, "provider", "list"), temporary)
    settings_before = _run(_cli(instance, "settings", "get"), temporary)

    cache_root = instance_cache_root(instance)
    _make_writable(cache_root)
    shutil.rmtree(cache_root)
    providers_after = _run(_cli(instance, "provider", "list"), temporary)
    settings_after = _run(_cli(instance, "settings", "get"), temporary)
    with _running_host(instance, temporary):
        rebuilt = _store_entries(instance)

    assert configured.returncode == 0, configured.stderr[-4000:]
    assert providers_after.returncode == 0, providers_after.stderr[-4000:]
    assert providers_after.stdout == providers_before.stdout
    assert settings_after.returncode == 0, settings_after.stderr[-4000:]
    assert settings_after.stdout == settings_before.stdout
    assert set(builtins) <= set(rebuilt)
    _assert_entries_hold_their_digests(rebuilt, builtins)
