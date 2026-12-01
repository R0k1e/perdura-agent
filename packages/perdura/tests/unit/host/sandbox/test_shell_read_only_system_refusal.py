"""A write the read-only Host system tree refused points to shell.external.

The ordinary Shell and shell.sudo both run in the Task's view, where the Host
root is mounted read-only, so an installer there meets EROFS on a system path.
The refusal names that shape and the surface that installs system software,
whichever way the tool spells the path in its own message.
"""

from __future__ import annotations

import pytest
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from perdura.abi.plugin.shell_denial import (
    ShellBoundaryDenialDetails,
    ShellRefusalKind,
    ShellRefusalRoute,
    shell_boundary_denial,
)
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation

_WRITABLE_ROOTS = ("/task/workdir",)
_CWD = "/task/workdir"


def _system_path(path: str) -> bool:
    return not path.startswith(("/task/", "/home/"))


def _denial(stderr: str) -> ShellBoundaryDenialDetails:
    fields = detect_boundary_violation(
        exit_code=2,
        stderr=stderr,
        writable_roots=_WRITABLE_ROOTS,
        cwd=_CWD,
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        system_path=_system_path,
    )
    assert fields is not None, stderr
    error = shell_boundary_denial(
        {"exit_code": 2, "stdout": "", "stderr": stderr, **fields},
        invocation_id="invocation",
    )
    assert error is not None
    return ShellBoundaryDenialDetails.model_validate(error.details)


@pytest.mark.parametrize(
    ("stderr", "denied_path"),
    [
        (
            "dpkg: error: unable to access the dpkg database directory "
            "/var/lib/dpkg: Read-only file system\n",
            "/var/lib/dpkg",
        ),
        (
            "E: Could not open lock file /var/lib/dpkg/lock-frontend - "
            "open (30: Read-only file system)\n",
            "/var/lib/dpkg/lock-frontend",
        ),
        (
            "touch: cannot touch '/usr/local/bin/tool': Read-only file system\n",
            "/usr/local/bin/tool",
        ),
    ],
)
def test_a_read_only_system_path_names_its_kind_and_the_external_route(
    stderr: str, denied_path: str
) -> None:
    details = _denial(stderr)

    assert details.refusal_kind is ShellRefusalKind.READ_ONLY_SYSTEM_PATH
    assert details.route is ShellRefusalRoute.SHELL_EXTERNAL
    assert details.denied_path == denied_path


def test_a_read_only_path_outside_the_system_tree_keeps_its_own_shape() -> None:
    details = _denial(
        "touch: cannot touch '/home/person/notes': Read-only file system\n"
    )

    assert details.refusal_kind is None
    assert details.route is None
    assert details.denied_path == "/home/person/notes"
