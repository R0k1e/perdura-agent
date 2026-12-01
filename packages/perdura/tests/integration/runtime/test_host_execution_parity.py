"""Behavior: the Python sandbox and a Shell session read one policy.

Before this each built its own child environment from a private name list, so a
command an Agent ran through Shell could resolve an executable its own Python
process could not, and the two disagreed about which Host values existed at
all. These cases put the same Host snapshot, the same policy and the same
``.env`` layers into both launchers and compare what each produced.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.execution.process_environment import (
    EnvironmentBoundaryError,
    EnvironmentFilter,
    EnvironmentFilterAction,
    EnvironmentInheritance,
    HostExecutionPolicy,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.infra.runtime.sandbox.process_env import build_sandbox_env
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.primitive.identities import ContextId, RunId

_PROVIDER_ENV_MUTATORS = build_test_provider_registry().sandbox_env_mutators(
    chain=INSTANCE_CONFIGURATION_CHAIN
)

_HOST = {
    "PATH": "/host/bin",
    "HOME": "/host/home",
    "SAMPLE": "host",
    "EXISTING_API_TOKEN": "authenticated-cli-token",
}


def _layers(tmp_path: Path) -> tuple[Path, Path]:
    shared = tmp_path / "shared"
    workdir = tmp_path / "workdir"
    shared.mkdir()
    workdir.mkdir()
    (shared / ".env").write_text("SAMPLE=job\nONLY_JOB=job\n", encoding="utf-8")
    (workdir / ".env").write_text("SAMPLE=task\nONLY_TASK=task\n", encoding="utf-8")
    return shared, workdir


def _captured_layers(shared: Path, workdir: Path) -> CapturedTaskDotenv:
    """Supply the fixture's actual inputs to both pure environment composers."""
    return CapturedTaskDotenv(
        job_text=(shared / ".env").read_text(encoding="utf-8"),
        task_text=(workdir / ".env").read_text(encoding="utf-8"),
    )


def _python_environment(
    *,
    snapshot,
    policy: HostExecutionPolicy,
    shared: Path,
    workdir: Path,
) -> dict[str, str]:
    return build_sandbox_env(
        host_environment=snapshot,
        host_execution=policy,
        cmd_addr="ipc://cmd",
        evt_addr="ipc://evt",
        patch_config_path=workdir / "patch.json",
        runtime_identity=derive_run_runtime_identity(
            ContextId("context-host-execution-parity"), RunId("run-a"), 1
        ),
        blob_namespace="abcdefghijklmnopqrstuv",
        provider_env_mutators=_PROVIDER_ENV_MUTATORS,
        task_dotenv=_captured_layers(shared, workdir),
        workdir=workdir,
    )


def _shell_environment(
    *,
    snapshot,
    policy: HostExecutionPolicy,
    shared: Path,
    workdir: Path,
) -> dict[str, str]:
    session = PersistentShell(
        host_environment=snapshot,
        host_execution=policy,
        task_dotenv=_captured_layers(shared, workdir),
        bwrap_cmd=None,
    )
    session.start(str(workdir))
    return session.get_env()


class TestPythonAndShellShareOnePolicy:
    def test_both_resolve_executables_from_the_same_host_path(
        self,
        tmp_path: Path,
    ) -> None:
        shared, workdir = _layers(tmp_path)
        snapshot = capture_host_execution_snapshot(_HOST)
        policy = HostExecutionPolicy()

        python = _python_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )
        shell = _shell_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )

        assert python["PATH"] == shell["PATH"] == "/host/bin"
        assert python["HOME"] == shell["HOME"] == "/host/home"

    def test_both_apply_the_job_and_task_layers_in_the_same_order(
        self,
        tmp_path: Path,
    ) -> None:
        shared, workdir = _layers(tmp_path)
        snapshot = capture_host_execution_snapshot(_HOST)
        policy = HostExecutionPolicy()

        python = _python_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )
        shell = _shell_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )

        for environment in (python, shell):
            assert environment["SAMPLE"] == "task"
            assert environment["ONLY_JOB"] == "job"
            assert environment["ONLY_TASK"] == "task"

    def test_one_include_decides_an_undeclared_host_name_for_both(
        self,
        tmp_path: Path,
    ) -> None:
        """There is no second, Shell-only allowlist to disagree with."""

        shared, workdir = _layers(tmp_path)
        snapshot = capture_host_execution_snapshot(_HOST)
        default = HostExecutionPolicy()
        opened = HostExecutionPolicy(
            filters=(
                EnvironmentFilter(
                    pattern="EXISTING_API_TOKEN",
                    action=EnvironmentFilterAction.INCLUDE,
                ),
            )
        )

        for policy, expected in ((default, False), (opened, True)):
            python = _python_environment(
                snapshot=snapshot,
                policy=policy,
                shared=shared,
                workdir=workdir,
            )
            shell = _shell_environment(
                snapshot=snapshot,
                policy=policy,
                shared=shared,
                workdir=workdir,
            )
            assert ("EXISTING_API_TOKEN" in python) is expected
            assert ("EXISTING_API_TOKEN" in shell) is expected

    def test_neither_carries_a_reserved_name_and_both_refuse_the_same_one(
        self,
        tmp_path: Path,
    ) -> None:
        shared, workdir = _layers(tmp_path)
        snapshot = capture_host_execution_snapshot(
            {
                **_HOST,
                "PERDURA_INSTANCE_DIR": "/host/instance",
                "HTTP_PROXY": "http://p",
            }
        )
        policy = HostExecutionPolicy()

        python = _python_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )
        _shell_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )

        assert python["PERDURA_RUNTIME_IDENTITY"] == derive_run_runtime_identity(
            ContextId("context-host-execution-parity"), RunId("run-a"), 1
        )

        (workdir / ".env").write_text(
            "PERDURA_RUNTIME_IDENTITY=forged\n", encoding="utf-8"
        )
        for build in (_python_environment, _shell_environment):
            with pytest.raises(EnvironmentBoundaryError):
                build(
                    snapshot=snapshot,
                    policy=policy,
                    shared=shared,
                    workdir=workdir,
                )

    def test_building_either_environment_leaves_this_process_untouched(
        self,
        tmp_path: Path,
    ) -> None:
        shared, workdir = _layers(tmp_path)
        snapshot = capture_host_execution_snapshot(_HOST)
        policy = HostExecutionPolicy(inherit=EnvironmentInheritance.CORE)
        before = dict(os.environ)

        _python_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )
        _shell_environment(
            snapshot=snapshot,
            policy=policy,
            shared=shared,
            workdir=workdir,
        )

        assert dict(os.environ) == before


pytestmark = pytest.mark.contract_family("runtime.host")
