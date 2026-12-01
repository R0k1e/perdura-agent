from __future__ import annotations

import multiprocessing
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Barrier

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.security import api_token as credential_module
from perdura.infra.persistence.security.api_token import (
    InstanceApiToken,
    read_api_token_file,
)

pytestmark = [
    pytest.mark.contract_family("public.api"),
    pytest.mark.no_dashboard_release_input,
]


def _acquire_in_process(root: Path, connection: Connection) -> None:
    with connection:
        connection.send("ready")
        connection.recv()
        connection.send(InstanceApiToken(root).ensure())


def test_concurrent_threads_share_one_complete_owner_only_token(tmp_path: Path) -> None:
    root = tmp_path / "instance"
    gate = Barrier(16)

    def acquire() -> str:
        gate.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return InstanceApiToken(root).ensure()

    with ThreadPoolExecutor(max_workers=16) as executor:
        tokens = list(executor.map(lambda _: acquire(), range(16)))

    authority = InstanceApiToken(root)
    authority.ensure()
    assert len(set(tokens)) == 1
    assert len(tokens[0]) >= 43
    assert authority.read() == tokens[0]
    assert stat.S_IMODE(authority.path.stat().st_mode) == 0o600
    assert stat.S_ISREG(authority.path.stat().st_mode)
    assert authority.path.stat().st_uid == os.getuid()
    assert authority.verify(tokens[0])
    assert not authority.verify("wrong-token")


def test_concurrent_processes_share_one_created_token(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    pairs = [context.Pipe() for _ in range(4)]
    children = [
        context.Process(target=_acquire_in_process, args=(tmp_path, child))
        for _parent, child in pairs
    ]
    try:
        for process in children:
            process.start()
        for parent, child in pairs:
            child.close()
            assert parent.poll(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert parent.recv() == "ready"
        for parent, _child in pairs:
            parent.send("acquire")
        tokens = []
        for parent, _child in pairs:
            assert parent.poll(RUNTIME_OBSERVATION_BUDGET_SECONDS)
            tokens.append(parent.recv())
        for process in children:
            process.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert process.exitcode == 0
        assert len(set(tokens)) == 1
        observer = InstanceApiToken(tmp_path)
        observer.ensure()
        assert observer.verify(tokens[0])
    finally:
        for parent, child in pairs:
            parent.close()
            child.close()
        for process in children:
            if process.is_alive():
                process.terminate()
                process.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def test_rotation_replaces_credential_seen_by_existing_authorities(
    tmp_path: Path,
) -> None:
    authority = InstanceApiToken(tmp_path)
    observer = InstanceApiToken(tmp_path)
    previous = authority.ensure()
    observer.ensure()
    replacement = authority.rotate()

    assert replacement != previous
    assert observer.read() == replacement
    assert authority.verify(replacement)
    assert not authority.verify(previous)
    assert observer.verify(previous)
    assert authority.ensure() == replacement
    assert stat.S_IMODE(authority.path.stat().st_mode) == 0o600
    assert previous not in repr(authority)
    assert replacement not in repr(authority)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "public"])
def test_unsafe_existing_token_is_refused_unchanged(tmp_path: Path, kind: str) -> None:
    authority = InstanceApiToken(tmp_path / "instance")
    authority.path.parent.mkdir(parents=True)
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("untouched", encoding="utf-8")
    if kind == "symlink":
        authority.path.symlink_to(unrelated)
    elif kind == "hardlink":
        unrelated.chmod(0o600)
        authority.path.hardlink_to(unrelated)
    elif kind == "directory":
        authority.path.mkdir()
    else:
        authority.path.write_text("public-token", encoding="utf-8")
        authority.path.chmod(0o644)

    with pytest.raises((OSError, ValueError)):
        authority.ensure()
    with pytest.raises((OSError, ValueError)):
        authority.rotate()
    assert unrelated.read_text(encoding="utf-8") == "untouched"


def test_malformed_credential_is_refused_without_disclosing_its_contents(
    tmp_path: Path,
) -> None:
    authority = InstanceApiToken(tmp_path)
    authority.path.parent.mkdir(parents=True)
    malformed_material = "malformed credential material"
    authority.path.write_text(malformed_material, encoding="utf-8")
    authority.path.chmod(0o600)

    with pytest.raises(ValueError) as refusal:
        authority.read()
    assert malformed_material not in str(refusal.value)
    assert authority.path.read_text(encoding="utf-8") == malformed_material


def test_explicit_owner_token_file_accepts_redirected_text(tmp_path: Path) -> None:
    token = InstanceApiToken(tmp_path / "instance").ensure()
    copied = tmp_path / "copied-token"
    copied.write_text(f"{token}\n", encoding="utf-8")
    copied.chmod(0o600)

    assert read_api_token_file(copied) == token
    copied.chmod(0o644)
    with pytest.raises(ValueError):
        read_api_token_file(copied)


@pytest.mark.parametrize(
    ("user_agent", "platform", "browser"),
    [
        ("Mozilla/5.0 (iPhone) Version/18.0 Mobile Safari/604.1", "iPhone", "Safari"),
        (
            "Mozilla/5.0 (Linux; Android 15) Chrome/130.0 Mobile Safari/537.36",
            "Android",
            "Chrome",
        ),
        ("Mozilla/5.0 (Macintosh) Chrome/130.0 Safari/537.36", "Mac", "Chrome"),
    ],
)
def test_device_identity_and_activity_survive_owner_rename_and_reopening(
    tmp_path: Path,
    user_agent: str,
    platform: str,
    browser: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = "2026-10-28T12:00:00+00:00"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(observed_at)

    monkeypatch.setattr(credential_module, "datetime", Clock)
    authority = InstanceApiToken(tmp_path)
    authority.ensure()
    code, display = authority.issue_pairing_code()
    _status, admission = authority.begin_pairing(
        code, user_agent=user_agent, source_address="203.0.113.8"
    )
    assert admission is not None
    assert admission.label.split(" · ") == [platform, browser]
    device = authority.allow_pairing(admission.pairing_id)
    assert device is not None
    cookie = authority.poll_pairing(admission.pairing_id)
    assert isinstance(cookie, str)
    observed_at = "2026-10-28T12:01:00+00:00"
    assert authority.verify(cookie, dashboard_session=True)
    assert authority.list_devices()[0].last_seen_at == observed_at
    # A name that resembles a verification code is still an owner-selected name.
    assert authority.rename_device(device.device_id, display)
    authority.flush_devices()
    restored = InstanceApiToken(tmp_path)
    restored.ensure()
    (retained,) = restored.list_devices()
    assert retained.label == display
    assert retained.created_at == device.created_at
    assert retained.last_seen_at == observed_at
    assert restored.verify(cookie, dashboard_session=True)
