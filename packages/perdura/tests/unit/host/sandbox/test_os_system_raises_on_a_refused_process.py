"""`os.system` raises when the boundary refuses process creation.

libc `system` answers a shell it could not start with the status of a command
that was not found, so `os.system` is the one spawn route that returns under a
boundary every other route raises under. The sandbox asks the kernel what that
status meant: a refusal raises `PermissionError`, and a boundary that admits
process creation keeps every status `os.system` returned.
"""

from __future__ import annotations

import errno
import os

import pytest
from perdura.abi.execution.sandbox import ProcessMode
from perdura.infra.runtime.sandbox import patches

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_SHELL_DID_NOT_RUN = 127 << 8
_COMMAND_FAILED = 3 << 8

pytestmark = pytest.mark.skipif(
    not hasattr(os, "posix_spawn"), reason="os.system is left alone without posix_spawn"
)


def _refuse_process_creation(*_arguments: object, **_options: object) -> int:
    raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), "/bin/sh")


def _installed_over(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """Install the sandbox's `os.system` over a libc that returns `status`."""

    monkeypatch.setattr(os, "system", lambda _command: status)
    patches.install_sandbox_restrictions(ProcessMode.ALLOW, guarantees=())


def test_a_refused_shell_raises_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _installed_over(monkeypatch, _SHELL_DID_NOT_RUN)
    monkeypatch.setattr(os, "posix_spawn", _refuse_process_creation)

    with pytest.raises(PermissionError) as refused:
        os.system("echo x")

    assert refused.value.errno == errno.EPERM


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The only shell input is the exit-status builtin, observed through the installed process-refusal adapter.",
)
def test_a_failed_command_is_not_put_to_the_kernel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _installed_over(monkeypatch, _COMMAND_FAILED)
    monkeypatch.setattr(os, "posix_spawn", _refuse_process_creation)

    assert os.system("exit 3") == _COMMAND_FAILED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The shell strings interpolate only integer exit codes into the exit builtin; they contain no external command.",
)
def test_where_processes_are_admitted_every_status_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real `os.system` and the real kernel, on a host that spawns."""

    monkeypatch.setattr(os, "system", os.system)
    patches.install_sandbox_restrictions(ProcessMode.ALLOW, guarantees=())

    statuses = {
        code: os.waitstatus_to_exitcode(os.system(f"exit {code}"))
        for code in (0, 3, 127)
    }

    assert statuses == {0: 0, 3: 3, 127: 127}
