#!/usr/bin/python3 -IS
"""The namespace operations that must run in a freshly executed process.

``unshare(CLONE_NEWUSER)`` and ``setns(CLONE_NEWUSER)`` both require a
single-threaded caller. A callback that runs between fork and exec is not one:
the event loop this runtime uses spawns children through libuv, whose child
still carries a second thread at that point, and the kernel answers ``EINVAL``.
Every such operation therefore happens here, after ``exec``, where the process
has exactly one thread by construction.

One Task owns one user namespace. The copy-on-write Host home lives in a mount
namespace it owns, and each strict Shell session's transparent gateway lives in
a network namespace it also owns. A process can belong to only one user
namespace, so both must be created under the same one or no process could join
both.

This standard-library-only file is installed root-owned and executed with the
system interpreter in isolated mode before every Linux sandbox construction.
"""

from __future__ import annotations

import ctypes
import ipaddress
import os
import select
import signal
import socket
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from enum import Enum

CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
MS_REC = 0x4000
MS_PRIVATE = 0x40000

PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_RAISE = 2
CAP_NET_BIND_SERVICE = 10
CAP_NET_ADMIN = 12
_CAP_VERSION_3 = 0x20080522
# CAP_NET_ADMIN installs the loopback link, the route and the redirect;
# CAP_NET_BIND_SERVICE binds the private resolver on port 53, which is the only
# port a resolver file can name. Both are scoped to the Task's own network
# namespace and to nothing else.
_AMBIENT_NETWORK_CAPABILITIES = (CAP_NET_ADMIN, CAP_NET_BIND_SERVICE)

HOME_SETUP_COMMAND = "home-setup"
GATEWAY_SETUP_COMMAND = "gateway-setup"
JOIN_COMMAND = "join"
NAMESPACE_READY_MARKER = "task-namespace-ready"
ABSENT_DESCRIPTOR = -1
ARGV_SEPARATOR = "--"
ORDINARY_UID = 1000
_MAPPING_TIMEOUT_SECONDS = 5.0


class NamespaceCredential(str, Enum):
    """Not ``StrEnum``: the system interpreter may be older than Python 3.11."""

    ORDINARY = "ordinary"
    ELEVATED = "elevated"

    def __str__(self) -> str:
        return self.value


_OVERLAY = b"overlay"
_IP_COMMAND = "ip"
CONSTRUCTOR_PATH = "/usr/local/libexec/perdura/task-namespace-entry"
BWRAP_COMMAND = "bwrap"
PAYLOAD_COMMAND = "payload-exec"
GATEWAY_ADDRESS = "127.0.0.1"
# The one local address the gateway dials the namespace's own loopback from.
# The redirect leaves a connection from it alone, so the gateway reaches a Task
# listener without being redirected back to itself.
GATEWAY_DIAL_ADDRESS = "127.0.0.2"
DNS_PORT = 53
IP_RECVORIGDSTADDR = 20
IP_TRANSPARENT = 19
NFT_TABLE = "perdura_task_gateway"


class _CapHeader(ctypes.Structure):
    _fields_ = (("version", ctypes.c_uint32), ("pid", ctypes.c_int))


class _CapData(ctypes.Structure):
    _fields_ = (
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    )


def _libc() -> ctypes.CDLL:
    library = ctypes.CDLL(None, use_errno=True)
    library.unshare.argtypes = [ctypes.c_int]
    library.setns.argtypes = [ctypes.c_int, ctypes.c_int]
    library.setresuid.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    library.setresgid.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    library.mount.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
    ]
    library.capget.argtypes = [
        ctypes.POINTER(_CapHeader),
        ctypes.POINTER(_CapData),
    ]
    library.capset.argtypes = [
        ctypes.POINTER(_CapHeader),
        ctypes.POINTER(_CapData),
    ]
    return library


def _fail(operation: str, detail: str) -> None:
    code = ctypes.get_errno()
    raise OSError(
        code,
        f"task_namespace_entry.py:{operation}: {detail}; reason={os.strerror(code)!r}",
    )


def _write_process_file(path: str, value: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(value)


def overlay_options(lower: str, upper: str, work: str) -> bytes:
    """Render the overlay mount options for one Task-private view."""

    for label, value in (("lower", lower), ("upper", upper), ("work", work)):
        if "," in value:
            raise ValueError(
                "task_namespace_entry.py:overlay_options: an overlay layer path "
                "may not contain ',', which separates one mount option from the "
                f"next; layer={label!r} path={value!r}"
            )
    # ':' is reserved only inside `lowerdir`, where it stacks lower layers.
    # `upperdir` and `workdir` end at the next ',', so a Task directory named
    # after a delegated Task's `task:<operation-id>` identity is expressible.
    if ":" in lower:
        raise ValueError(
            "task_namespace_entry.py:overlay_options: a lower layer path may not "
            "contain ':', which separates one stacked lower layer from the next; "
            f"path={lower!r}"
        )
    # userxattr is the attribute namespace an unprivileged overlay may write;
    # without it the kernel falls back and reports it on every mount.
    return (f"lowerdir={lower},upperdir={upper},workdir={work},userxattr").encode()


def _write_identity_maps(pid: int) -> None:
    process_root = f"/proc/{pid}"
    for name in ("uid_map", "gid_map"):
        with open(f"/proc/self/{name}", encoding="ascii") as parent_map:
            ranges = [line.split() for line in parent_map]
        # Keep only identities the privileged caller already holds. The child
        # maps them to the same IDs in its immediate parent, not the Host IDs
        # in the second column of a potentially nested parent's map.
        mapping = "\n".join(f"{start} {start} {count}" for start, _, count in ranges)
        _write_process_file(f"{process_root}/{name}", mapping)


def _mapping_child(start_fd: int, result_fd: int, target_pid: int) -> None:
    try:
        if os.read(start_fd, 1) != b"1":
            os._exit(2)
        _write_identity_maps(target_pid)
        os.write(result_fd, b"ok")
        os._exit(0)
    except BaseException as error:
        message = f"{type(error).__name__}: {error}".encode()[:4096]
        os.write(result_fd, message)
        os._exit(1)


def _await_identity_mapping(mapper_pid: int, result_fd: int) -> None:
    waiter = select.poll()
    waiter.register(result_fd, select.POLLIN)
    if not waiter.poll(_MAPPING_TIMEOUT_SECONDS * 1000):
        os.kill(mapper_pid, signal.SIGKILL)
        os.waitpid(mapper_pid, 0)
        _fail(
            "_await_identity_mapping",
            f"identity mapper timed out after {_MAPPING_TIMEOUT_SECONDS} seconds",
        )
    result = os.read(result_fd, 4096)
    _, status = os.waitpid(mapper_pid, 0)
    if os.waitstatus_to_exitcode(status) == 0 and result == b"ok":
        return
    _fail(
        "_await_identity_mapping",
        "identity mapper failed; "
        f"exit_code={os.waitstatus_to_exitcode(status)} "
        f"reason={result.decode('utf-8', errors='replace')!r}",
    )


def _create_root_user_namespace(library: ctypes.CDLL, flags: int) -> None:
    start_read, start_write = os.pipe()
    result_read, result_write = os.pipe()
    mapper_pid = os.fork()
    if mapper_pid == 0:
        os.close(start_write)
        os.close(result_read)
        _mapping_child(start_read, result_write, os.getppid())
    os.close(start_read)
    os.close(result_write)
    try:
        if library.unshare(CLONE_NEWUSER | flags) != 0:
            _fail(
                "_create_root_user_namespace",
                f"unshare(CLONE_NEWUSER|{flags:#x}) failed",
            )
        os.write(start_write, b"1")
        _await_identity_mapping(mapper_pid, result_read)
    finally:
        os.close(start_write)
        os.close(result_read)
        with suppress(ChildProcessError):
            waited_pid, _ = os.waitpid(mapper_pid, os.WNOHANG)
            if waited_pid == 0:
                os.kill(mapper_pid, signal.SIGKILL)
                os.waitpid(mapper_pid, 0)


def _create_user_namespace(library: ctypes.CDLL, flags: int) -> None:
    uid = os.getuid()
    gid = os.getgid()
    if uid == 0 and gid == 0:
        _create_root_user_namespace(library, flags)
        return
    if library.unshare(CLONE_NEWUSER | flags) != 0:
        _fail("_create_user_namespace", f"unshare(CLONE_NEWUSER|{flags:#x}) failed")
    _write_process_file("/proc/self/setgroups", "deny")
    _write_process_file("/proc/self/uid_map", f"{uid} {uid} 1")
    _write_process_file("/proc/self/gid_map", f"{gid} {gid} 1")


def _enter_namespaces(
    library: ctypes.CDLL,
    descriptors: Sequence[tuple[int, int, str]],
) -> None:
    for descriptor, flag, label in descriptors:
        if descriptor == ABSENT_DESCRIPTOR:
            continue
        if library.setns(descriptor, flag) != 0:
            _fail("_enter_namespaces", f"setns({label}) failed; fd={descriptor}")
        os.close(descriptor)


def _raise_ambient_network_capabilities(library: ctypes.CDLL) -> None:
    """Keep the two network capabilities across every following ``exec``.

    The Task user namespace maps the ordinary Host uid rather than root, so an
    exec of an ordinary binary would drop every capability. The ambient set is
    the one mechanism that survives that transition, and it carries only the two
    capabilities the namespace's own configuration and resolver need.
    """

    header = _CapHeader(_CAP_VERSION_3, 0)
    data = (_CapData * 2)()
    if library.capget(ctypes.byref(header), data) != 0:
        _fail("_raise_ambient_network_capabilities", "capget failed")
    data[0].inheritable = data[0].permitted
    data[1].inheritable = data[1].permitted
    if library.capset(ctypes.byref(header), data) != 0:
        _fail("_raise_ambient_network_capabilities", "capset failed")
    for capability in _AMBIENT_NETWORK_CAPABILITIES:
        if library.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE, capability, 0, 0) != 0:
            _fail(
                "_raise_ambient_network_capabilities",
                f"prctl(PR_CAP_AMBIENT_RAISE) failed; capability={capability}",
            )


def _run_configuration(arguments: Sequence[str]) -> None:
    completed = subprocess.run(
        list(arguments),
        capture_output=True,
        check=False,
    )
    if completed.returncode == 0:
        return
    raise OSError(
        "task_namespace_entry.py:_run_configuration: configuring the Task "
        f"network namespace failed; command={list(arguments)!r} "
        f"returncode={completed.returncode} "
        f"stderr={completed.stderr.decode('utf-8', errors='replace').strip()!r}"
    )


def _home_setup(lower: str, upper: str, work: str, merged: str) -> None:
    library = _libc()
    _create_user_namespace(library, CLONE_NEWNS)
    if library.mount(None, b"/", None, MS_REC | MS_PRIVATE, None) != 0:
        _fail("_home_setup", "making the mount tree private failed")
    if (
        library.mount(
            _OVERLAY,
            merged.encode("utf-8"),
            _OVERLAY,
            0,
            overlay_options(lower, upper, work),
        )
        != 0
    ):
        _fail(
            "_home_setup",
            "mounting the copy-on-write Host home failed; "
            f"lower={lower!r} upper={upper!r} work={work!r} merged={merged!r}",
        )
    sys.stdout.write(f"{NAMESPACE_READY_MARKER}\n")
    sys.stdout.flush()
    # Hold the namespaces until the runtime has opened descriptors to them; the
    # runtime then closes this process's input and the descriptors keep both
    # namespaces alive with no process of their own.
    sys.stdin.read()


def render_ruleset(*, gateway_port: int) -> str:
    """Render the one nftables ruleset a Task network namespace carries.

    Link-local destinations return before the redirect, and so does UDP to
    loopback, which stays in the Task's own namespace. A TCP stream to loopback
    is redirected like every other one, so the gateway can serve it from a
    Task listener or forward it to the Host's loopback; only the gateway's own
    listener (an explicit proxy client) and the connections the gateway itself
    dials from its reserved address return. Every other TCP stream and UDP
    datagram reaches the same endpoint gateway. Raw IP and every transport
    without a host-and-port endpoint are rejected.
    """

    if not 1 <= gateway_port <= 65535:
        raise ValueError(
            "task_namespace_entry.py:render_ruleset: the gateway listener "
            f"needs a concrete port; gateway_port={gateway_port!r}"
        )
    return f"""
table ip {NFT_TABLE} {{
  chain output {{
    type nat hook output priority -100; policy accept;
    ip saddr {GATEWAY_DIAL_ADDRESS} return
    ip daddr {GATEWAY_ADDRESS} tcp dport {gateway_port} return
    ip daddr 169.254.0.0/16 return
    meta l4proto tcp redirect to :{gateway_port}
  }}
  chain intercept {{
    type filter hook prerouting priority -150; policy accept;
    ip daddr 127.0.0.0/8 return
    ip daddr 169.254.0.0/16 return
    meta l4proto udp tproxy to :{gateway_port} accept
  }}
  chain egress {{
    type filter hook output priority 0; policy accept;
    ip daddr 127.0.0.0/8 accept
    ip daddr 169.254.0.0/16 accept
    meta l4proto {{ tcp, udp }} accept
    reject
  }}
}}
"""


def _gateway_setup(
    user_namespace_fd: int,
    mount_namespace_fd: int,
    argv: Sequence[str],
) -> None:
    """Create the Task-private network namespace and exec the gateway into it.

    The namespace keeps only loopback. Every address is routed to it as a local
    address so a connect never fails on routing before the redirect can act;
    nothing can leave, because no interface but loopback exists. Construction
    binds the listeners and configures interception before the incapable exec.
    """

    library = _libc()
    namespace_before = os.stat("/proc/self/ns/net").st_ino
    if user_namespace_fd == ABSENT_DESCRIPTOR:
        _create_user_namespace(library, CLONE_NEWNET)
    else:
        _enter_namespaces(
            library,
            (
                (user_namespace_fd, CLONE_NEWUSER, "user"),
                (mount_namespace_fd, CLONE_NEWNS, "mount"),
            ),
        )
        if library.unshare(CLONE_NEWNET) != 0:
            _fail("_gateway_setup", "unshare(CLONE_NEWNET) failed")
    if os.stat("/proc/self/ns/net").st_ino == namespace_before:
        raise OSError("gateway construction did not create a fresh network namespace")
    _write_process_file("/proc/sys/net/ipv4/ip_unprivileged_port_start", "0")
    _raise_ambient_network_capabilities(library)
    _run_configuration((_IP_COMMAND, "link", "set", "lo", "up"))
    _run_configuration(
        (_IP_COMMAND, "route", "add", "local", "default", "dev", "lo", "table", "local")
    )
    with (
        socket.socket() as tcp,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns,
    ):
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp.bind((GATEWAY_ADDRESS, 0))
        tcp.listen(128)
        port = int(tcp.getsockname()[1])
        udp.setsockopt(socket.SOL_IP, IP_TRANSPARENT, 1)
        udp.setsockopt(socket.SOL_IP, IP_RECVORIGDSTADDR, 1)
        udp.bind((str(ipaddress.IPv4Address(0)), port))
        dns.bind((GATEWAY_ADDRESS, DNS_PORT))
        completed = subprocess.run(
            ("nft", "-f", "-"),
            input=render_ruleset(gateway_port=port).encode(),
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise OSError(
                f"gateway ruleset failed: {completed.stderr.decode(errors='replace')}"
            )
        listeners = (tcp, udp, dns)
        for listener in listeners:
            os.set_inheritable(listener.fileno(), True)
        _exec_payload(library, (*argv, *(str(item.fileno()) for item in listeners)))


def _drop_capabilities(library: ctypes.CDLL) -> None:
    # NOROOT prevents a uid-0 gateway from regaining capabilities on exec.
    if os.getuid() == 0 and library.prctl(28, 1 | 2, 0, 0, 0) != 0:
        _fail("_drop_capabilities", "setting locked NOROOT securebits failed")
    if library.prctl(PR_CAP_AMBIENT, 4, 0, 0, 0) != 0:
        _fail("_drop_capabilities", "clearing ambient capabilities failed")
    header = _CapHeader(_CAP_VERSION_3, 0)
    data = (_CapData * 2)()
    if library.capset(ctypes.byref(header), data) != 0:
        _fail("_drop_capabilities", "clearing capabilities failed")


def _exec_payload(library: ctypes.CDLL, argv: Sequence[str]) -> None:
    _drop_capabilities(library)
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("LD_")
    }
    # The installed script first enters a sanitized handoff profile. Its initial
    # profile maps only system libraries, preventing loader injection. The second
    # isolated interpreter sets NNP before the stacked incapable payload exec.
    label = _apparmor_label()
    if label.startswith("perdura-task-namespace-entry"):
        os.execve(
            CONSTRUCTOR_PATH, (CONSTRUCTOR_PATH, PAYLOAD_COMMAND, *argv), environment
        )
    _payload_exec(library, argv, environment)


def _exec_elevated_payload(library: ctypes.CDLL, argv: Sequence[str]) -> None:
    if os.getuid() != 0:
        _exec_payload(library, argv)
        return
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("LD_")
    }
    if _apparmor_label().startswith("perdura-task-namespace-entry"):
        _write_process_file(
            "/proc/self/attr/exec",
            "exec perdura-task-namespace-entry//elevated_handoff",
        )
        os.execve(
            CONSTRUCTOR_PATH, (CONSTRUCTOR_PATH, PAYLOAD_COMMAND, *argv), environment
        )
    _payload_exec(library, argv, environment)


def _apparmor_label() -> str:
    try:
        with open("/proc/self/attr/current", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _payload_exec(
    library: ctypes.CDLL, argv: Sequence[str], environment: dict[str, str]
) -> None:
    if library.prctl(38, 1, 0, 0, 0) != 0:
        _fail("_payload_exec", "setting no_new_privs failed")
    os.execvpe(argv[0], list(argv), environment)


def _join(
    user_namespace_fd: int,
    mount_namespace_fd: int,
    network_namespace_fd: int,
    credential: NamespaceCredential,
    argv: Sequence[str],
) -> None:
    library = _libc()
    _enter_namespaces(
        library,
        (
            (user_namespace_fd, CLONE_NEWUSER, "user"),
            (mount_namespace_fd, CLONE_NEWNS, "mount"),
            (network_namespace_fd, CLONE_NEWNET, "net"),
        ),
    )
    if credential is NamespaceCredential.ORDINARY and os.getuid() == 0:
        if library.setresgid(ORDINARY_UID, ORDINARY_UID, ORDINARY_UID) != 0:
            _fail("_join", "setresgid for ordinary Shell failed")
        if library.setresuid(ORDINARY_UID, ORDINARY_UID, ORDINARY_UID) != 0:
            _fail("_join", "setresuid for ordinary Shell failed")
    if argv[0] == CONSTRUCTOR_PATH:
        main(argv[1:])
        return
    if credential is NamespaceCredential.ELEVATED:
        _exec_elevated_payload(library, argv)
    else:
        _exec_payload(library, argv)


def _split_descriptors(
    arguments: Sequence[str],
    *,
    count: int,
    command: str,
) -> tuple[tuple[int, ...], Sequence[str]]:
    if len(arguments) < count + 2 or arguments[count] != ARGV_SEPARATOR:
        raise ValueError(
            f"task_namespace_entry.py:main: {command} takes {count} descriptors, "
            f"{ARGV_SEPARATOR!r} and the command; arguments={list(arguments)!r}"
        )
    return tuple(int(value) for value in arguments[:count]), arguments[count + 1 :]


def main(arguments: Sequence[str]) -> int:
    if not arguments:
        raise ValueError(
            "task_namespace_entry.py:main: expected a command; "
            f"usage={HOME_SETUP_COMMAND}|{GATEWAY_SETUP_COMMAND}|{JOIN_COMMAND}"
        )
    command = arguments[0]
    if command == PAYLOAD_COMMAND:
        label = _apparmor_label()
        if not label.partition(" ")[0].endswith(("//handoff", "//elevated_handoff")):
            _exec_payload(_libc(), arguments[1:])
        _payload_exec(_libc(), arguments[1:], dict(os.environ))
        return 0
    if command == BWRAP_COMMAND:
        credential = NamespaceCredential(arguments[1])
        if (
            credential is NamespaceCredential.ELEVATED
            and os.getuid() == 0
            and _apparmor_label().startswith("perdura-task-namespace-entry")
        ):
            _write_process_file(
                "/proc/self/attr/exec",
                "exec perdura-task-namespace-entry//elevated_bwrap",
            )
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("LD_")
        }
        os.execvpe(arguments[2], list(arguments[2:]), environment)
    if command == HOME_SETUP_COMMAND:
        if len(arguments) != 5:
            raise ValueError(
                "task_namespace_entry.py:main: home-setup takes lower, upper, "
                f"work and merged; arguments={list(arguments)!r}"
            )
        _home_setup(arguments[1], arguments[2], arguments[3], arguments[4])
        return 0
    if command == GATEWAY_SETUP_COMMAND:
        descriptors, argv = _split_descriptors(
            arguments[1:], count=2, command=GATEWAY_SETUP_COMMAND
        )
        _gateway_setup(descriptors[0], descriptors[1], argv)
        return 0
    if command != JOIN_COMMAND:
        raise ValueError(
            "task_namespace_entry.py:main: unknown command; "
            f"command={command!r} "
            f"expected={(HOME_SETUP_COMMAND, GATEWAY_SETUP_COMMAND, JOIN_COMMAND)!r}"
        )
    descriptors, tail = _split_descriptors(arguments[1:], count=3, command=JOIN_COMMAND)
    if len(tail) < 2:
        raise ValueError(
            "task_namespace_entry.py:main: join takes a credential and command; "
            f"arguments={list(arguments)!r}"
        )
    credential = NamespaceCredential(tail[0])
    _join(descriptors[0], descriptors[1], descriptors[2], credential, tail[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
