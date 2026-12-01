"""Secret persistence keeps plaintext private at its public storage boundary."""

from __future__ import annotations

import fcntl
import io
import os
import select
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, current_thread

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.config.host_environment import TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
from perdura.infra.persistence.security.secrets import backend as backend_module
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.secrets"),
    pytest.mark.no_dashboard_release_input,
]


def test_secret_storage_is_private_before_the_first_plaintext_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "secrets"
    path = directory / "secrets.json"
    observed_modes: list[int] = []
    original_open = io.open

    def observe_open(file, mode="r", *args, **kwargs):
        stream = original_open(file, mode, *args, **kwargs)
        if "w" in mode and (isinstance(file, int) or Path(file).parent == directory):
            observed_modes.append(os.fstat(stream.fileno()).st_mode & 0o777)
        return stream

    monkeypatch.setattr(io, "open", observe_open)
    LocalSecretBackend(path).set("credential", "private-plaintext")

    assert observed_modes
    assert set(observed_modes) == {0o600}
    assert directory.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    assert LocalSecretBackend(path).get("credential") == "private-plaintext"


def test_concurrent_secret_writers_preserve_both_public_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "secrets" / "secrets.json"
    LocalSecretBackend(path).set("seed", "value")
    first_read = Event()
    competing_writer = Event()
    original_load = backend_module.load_json
    original_flock = fcntl.flock

    def load_with_overlap(raw: str):
        loaded = original_load(raw)
        if current_thread().name == "first-writer":
            first_read.set()
            if not competing_writer.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError(
                    "Competing writer did not enter the storage boundary"
                )
        elif current_thread().name == "second-writer":
            competing_writer.set()
        return loaded

    def lock_with_overlap(descriptor: int, operation: int) -> None:
        if current_thread().name == "second-writer" and operation == fcntl.LOCK_EX:
            competing_writer.set()
        original_flock(descriptor, operation)

    def write(name: str, thread_name: str) -> None:
        current_thread().name = thread_name
        LocalSecretBackend(path).set(name, name)

    monkeypatch.setattr(backend_module, "load_json", load_with_overlap)
    monkeypatch.setattr(fcntl, "flock", lock_with_overlap)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(write, "first", "first-writer")
        assert first_read.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        second = workers.submit(write, "second", "second-writer")
        first.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        second.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert LocalSecretBackend(path).list_names() == ["first", "second", "seed"]


_PROCESS_WRITER = """
import fcntl
import sys
from pathlib import Path
from perdura.infra.persistence.security.secrets import backend as module

path, role = Path(sys.argv[1]), sys.argv[2]
original_load, original_lock = module.load_json, fcntl.flock

def load(raw):
    value = original_load(raw)
    if role == 'first':
        print('loaded', flush=True)
        if sys.stdin.readline().strip() != 'release':
            raise ValueError('Writer release handshake failed')
    else:
        print('competing', flush=True)
    return value

def lock(descriptor, operation):
    if role == 'second' and operation == fcntl.LOCK_EX:
        print('competing', flush=True)
    return original_lock(descriptor, operation)

module.load_json = load
fcntl.flock = lock
module.LocalSecretBackend(path).set(role, role)
print('done', flush=True)
"""


def test_process_secret_writers_preserve_both_updates(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "secrets.json"
    LocalSecretBackend(path).set("seed", "value")
    children: list[subprocess.Popen[str]] = []
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError(
            "Secret writer integration requires the repository uv authority"
        )

    @local_launch_effect(
        LaunchEffect.PREPARED_RUNTIME,
        reason="The fixture resolves uv only for --no-sync python with the fixed private-file writer; role and path are data, and no dependency synchronization occurs.",
    )
    def start(role: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [uv, "run", "--no-sync", "python", "-c", _PROCESS_WRITER, str(path), role],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=subprocess_environment(
                also_forwarding=TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST
            ),
        )
        children.append(process)
        return process

    def line(process: subprocess.Popen[str]) -> str:
        if process.stdout is None or not select.select([process.stdout], [], [], 30)[0]:
            raise TimeoutError("Secret writer did not acknowledge the overlap boundary")
        return process.stdout.readline().strip()

    try:
        first = start("first")
        assert line(first) == "loaded"
        second = start("second")
        assert line(second) == "competing"
        assert first.stdin is not None
        first.stdin.write("release\n")
        first.stdin.flush()
        first_output, first_errors = first.communicate(
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        second_output, second_errors = second.communicate(
            timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert first.returncode == 0, (first_output, first_errors)
        assert second.returncode == 0, (second_output, second_errors)
        assert LocalSecretBackend(path).list_names() == ["first", "second", "seed"]
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
