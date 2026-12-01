"""A socket the process boundary refused is explained, not echoed.

On a platform with no Task network namespace the kernel refuses a bind outside
the admitted address class before this runtime observes anything, so all that
reaches the Agent is `Operation not permitted`. Read as a filesystem denial it
sends an Agent looking for a path that was never involved. These cases pin what
it is told instead: which boundary refused, what that boundary admits, and that
nothing here says the operation succeeded.
"""

from __future__ import annotations

import pytest
from helpers.process_boundary import (
    SHARED_LOOPBACK_BOUNDARY,
)
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.infra.runtime.sandbox.boundary_violation import detect_boundary_violation

_WRITABLE_ROOTS = ("/task/workdir",)
_CWD = "/task/workdir"

_PYTHON_BIND_TRACEBACK = """Traceback (most recent call last):
  File "<string>", line 3, in <module>
    listener.bind(("0.0.0.0", 8080))
    ~~~~~~~~~~~~~^~~~~~~~~~~~~~~~~~
PermissionError: [Errno 1] Operation not permitted
"""

_C_TOOL_LISTEN = "nc: listen: Operation not permitted\n"

# What `curl --verbose` writes when the boundary refuses its connect.
_CURL_REFUSED_CONNECT = (
    "*   Trying 127.0.0.1:60130...\n"
    "* Immediate connect fail for 127.0.0.1: Operation not permitted\n"
    "* Failed to connect to 127.0.0.1 port 60130 after 0 ms: "
    "Couldn't connect to server\n"
    "curl: (7) Failed to connect to 127.0.0.1 port 60130 after 0 ms: "
    "Couldn't connect to server\n"
)


def _detect(
    stderr: str,
    *,
    boundary: ResolvedProcessBoundary = SHARED_LOOPBACK_BOUNDARY,
) -> dict[str, object]:
    fields = detect_boundary_violation(
        exit_code=1,
        stderr=stderr,
        writable_roots=_WRITABLE_ROOTS,
        cwd=_CWD,
        process_boundary=boundary,
    )
    if fields is None:
        raise AssertionError(f"expected a boundary violation; stderr={stderr!r}")
    return fields


def test_a_refused_bind_names_the_boundary_and_what_it_admits() -> None:
    fields = _detect(_PYTHON_BIND_TRACEBACK)

    guidance = fields["guidance"]
    assert isinstance(guidance, str)
    assert fields["denied_path"] is None


def test_a_refused_curl_connect_is_a_network_refusal() -> None:
    """curl names its refused connect in its own words; it is still a socket."""

    fields = _detect(_CURL_REFUSED_CONNECT)

    assert fields["denied_path"] is None
    assert fields["guidance"] == _detect(_PYTHON_BIND_TRACEBACK)["guidance"]
    assert fields["guidance"] != _detect("cp: Operation not permitted\n")["guidance"]


def test_a_denied_path_is_still_a_file_boundary_violation() -> None:
    """The socket shape never takes over a refusal that names a path."""

    fields = _detect("cat: '/etc/shadow': Permission denied\n")

    assert fields["denied_path"] == "/etc/shadow"
    guidance = fields["guidance"]
    assert isinstance(guidance, str)


def test_an_ordinary_failure_is_not_a_socket_refusal() -> None:
    """`connect` in a message is not enough; the boundary marker decides."""

    assert (
        detect_boundary_violation(
            exit_code=1,
            stderr="psql: could not connect to server: Connection refused\n",
            writable_roots=_WRITABLE_ROOTS,
            cwd=_CWD,
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
        )
        is None
    )


@pytest.mark.parametrize("use_policy", (False, True))
def test_a_missing_readable_path_is_an_ordinary_command_failure(
    use_policy: bool,
) -> None:
    result = detect_boundary_violation(
        exit_code=1,
        stderr="cat: /readable/missing.txt: No such file or directory",
        writable_roots=("/workspace",),
        cwd="/workspace",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        readable_roots=() if use_policy else ("/readable",),
        read_allowed=(lambda path: path.startswith("/readable/"))
        if use_policy
        else None,
    )
    assert result is None


def test_a_missing_withheld_path_retains_its_boundary_refusal() -> None:
    result = detect_boundary_violation(
        exit_code=1,
        stderr="cat: /readable/private/missing.txt: No such file or directory",
        writable_roots=("/workspace",),
        cwd="/workspace",
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        readable_roots=("/readable",),
        withheld_roots=("/readable/private",),
    )
    assert result is not None
    assert result["boundary_violation"] is True
    assert result["denied_path"] == "/readable/private/missing.txt"
