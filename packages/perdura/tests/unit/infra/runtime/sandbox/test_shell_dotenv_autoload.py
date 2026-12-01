"""Captured per-task and per-job dotenv layers compose the Shell environment.

Spec-independent: these assert the observable behavior (the environment a shell
session reports through its public ``get_env``) without importing any spec file
or loader, and without reaching into how the session composes it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.infra.runtime.sandbox.shell import PersistentShell


def _build_env(workdir: Path, shared_dir: Path | None) -> dict[str, str]:
    job = None if shared_dir is None else shared_dir / ".env"
    task = workdir / ".env"
    captured = CapturedTaskDotenv(
        job_text=job.read_text(encoding="utf-8")
        if job is not None and job.is_file()
        else None,
        task_text=task.read_text(encoding="utf-8") if task.is_file() else None,
    )
    session = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=captured,
    )
    session.start(str(workdir))
    return session.get_env()


class TestShellSessionAutoload:
    def test_merged_env_task_overrides_job(self, tmp_path: Path) -> None:
        workdir = tmp_path / "workdir"
        shared = tmp_path / "shared"
        (workdir / "shared").mkdir(parents=True)
        shared.mkdir()
        (shared / ".env").write_text("FOO=job_foo\nBAR=job_bar\n", encoding="utf-8")
        (workdir / ".env").write_text("FOO=task_foo\nBAZ=task_baz\n", encoding="utf-8")

        env = _build_env(workdir, shared)

        assert env["BAR"] == "job_bar"  # job-only key
        assert env["BAZ"] == "task_baz"  # task-only key
        assert env["FOO"] == "task_foo"  # task overrides job

    def test_written_env_takes_effect_on_next_session(self, tmp_path: Path) -> None:
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        _build_env(workdir, None)

        (workdir / ".env").write_text("QUX=q\n", encoding="utf-8")
        env_after = _build_env(workdir, None)
        assert env_after["QUX"] == "q"

    def test_missing_or_empty_env_is_a_no_op(self, tmp_path: Path) -> None:
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        # No .env files exist anywhere.
        env = _build_env(workdir, None)
        # Session build still succeeds; no keys injected from absent files. The
        # only forced key is the stable C locale used for boundary parsing.
        assert env["LC_ALL"] == "C"

    def test_a_dotenv_file_cannot_take_the_stable_boundary_locale(
        self,
        tmp_path: Path,
    ) -> None:
        """The runtime asserts LC_ALL above every overlay, not below it."""

        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / ".env").write_text("LC_ALL=fr_FR.UTF-8\n", encoding="utf-8")

        env = _build_env(workdir, None)

        assert env["LC_ALL"] == "C"

    def test_dotenv_load_does_not_mutate_process_environ(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / ".env").write_text(
            "PERDURA_AUTOLOAD_PROBE=present\n", encoding="utf-8"
        )
        monkeypatch.delenv("PERDURA_AUTOLOAD_PROBE", raising=False)

        env = _build_env(workdir, None)

        assert env["PERDURA_AUTOLOAD_PROBE"] == "present"
        assert "PERDURA_AUTOLOAD_PROBE" not in os.environ


def test_captured_dotenv_interpolation_uses_only_selected_startup_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = capture_host_execution_snapshot(
        {"LANG": "selected-language", "UNSELECTED_SECRET": "snapshot-private"}
    )
    monkeypatch.setenv("LANG", "ambient-language")
    monkeypatch.setenv("UNSELECTED_SECRET", "ambient-private")
    session = PersistentShell(
        host_environment=snapshot,
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(
            job_text=None,
            task_text="VISIBLE=${LANG}\nHIDDEN=${UNSELECTED_SECRET:-unselected}\n",
        ),
    )
    session.start(str(tmp_path))
    environment = session.get_env()
    assert environment["VISIBLE"] == "selected-language"
    assert environment["HIDDEN"] == "unselected"
    assert os.environ["LANG"] == "ambient-language"
    assert os.environ["UNSELECTED_SECRET"] == "ambient-private"


def test_captured_dotenv_keeps_prior_layers_escapes_and_defaults(
    tmp_path: Path,
) -> None:
    session = PersistentShell(
        host_environment=capture_host_execution_snapshot({}),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(
            job_text="FIRST=job\nBASE=job-base\n",
            task_text=(
                'FIRST=task\nCHAIN="${BASE}/${FIRST}"\n'
                'ESCAPED="line\\nnext"\nDEFAULT=${MISSING:-fallback}\n'
            ),
        ),
    )
    session.start(str(tmp_path))
    environment = session.get_env()
    assert environment["CHAIN"] == "job-base/task"
    assert environment["ESCAPED"] == "line\nnext"
    assert environment["DEFAULT"] == "fallback"


def test_captured_dotenv_preserves_duplicate_assignment_and_unset_order(
    tmp_path: Path,
) -> None:
    session = PersistentShell(
        host_environment=capture_host_execution_snapshot({}),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(
            job_text="A=one\nBEFORE=${A}\nA=two\nAFTER=${A}\nA\nUNSET=${A:-fallback}\n",
            task_text=(
                "A=task-one\nTASK_BEFORE=${A}\nA=task-two\n"
                "TASK_AFTER=${A}\nA\nTASK_UNSET=${A:-fallback}\n"
            ),
        ),
    )
    session.start(str(tmp_path))
    environment = session.get_env()
    assert environment["BEFORE"] == "one"
    assert environment["AFTER"] == "two"
    assert environment["UNSET"] == ""
    assert environment["TASK_BEFORE"] == "task-one"
    assert environment["TASK_AFTER"] == "task-two"
    assert environment["TASK_UNSET"] == ""
    assert "A" not in environment
