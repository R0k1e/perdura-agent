"""Stdlib-only entry before any Task environment startup code is importable."""

from __future__ import annotations

import array
import ctypes
import importlib
import importlib.util
import json
import os
import runpy
import select
import site
import socket
import sys
import tempfile
import time
import zoneinfo

BOOTSTRAP_MODULE = "perdura.infra.runtime.sandbox.bootstrap"
RUNTIME_UNIMPORTABLE_EXIT_CODE = 78
LINUX_VIEW_EXPORT = b"perdura-linux-view-1"
ROOT_VIEW_EXPORT = b"perdura-root-view-1"
VIEW_EXPORT_ACK = b"x"
# A spare waits unbound for one launch; see `bind_spare`.
SPARE_ARGUMENT = "--spare"
SPARE_BIND = b"perdura-spare-bind-1"
SPARE_UNBOUND_EXIT_CODE = 79


def export_initial_view() -> int:
    """Return kernel descriptors over the spawn owner's private stdout socket.

    The acknowledged socket becomes this process's channel to its Host. It
    leaves standard output for a descriptor no started program inherits, and
    that descriptor is the result.

    A root-only observation is not a Linux namespace or a Seatbelt policy
    proof. The Host must validate its expected platform and immutable binding
    intent before constructing any File execution artifact.
    """
    descriptors: list[int] = []
    try:
        if sys.platform == "linux":
            descriptors.extend(
                os.open(path, os.O_RDONLY | os.O_CLOEXEC)
                for path in ("/proc/self/ns/user", "/proc/self/ns/mnt")
            )
        descriptors.append(
            os.open(
                "/",
                getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC,
            )
        )
        with socket.socket(fileno=1) as channel:
            if channel.family != socket.AF_UNIX or channel.type != socket.SOCK_STREAM:
                raise RuntimeError(
                    "Bootstrap view export has no private spawn endpoint"
                )
            payload = LINUX_VIEW_EXPORT if sys.platform == "linux" else ROOT_VIEW_EXPORT
            sent = channel.sendmsg(
                [payload],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", descriptors))],
            )
            if sent != len(payload) or channel.recv(1) != VIEW_EXPORT_ACK:
                raise RuntimeError("Bootstrap view export was not acknowledged")
            return os.dup(1)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        # What Task code prints never reaches the channel.
        null = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.dup2(null, 1, inheritable=True)
        finally:
            if null != 1:
                os.close(null)


def activate_task_environment(environment: str) -> None:
    """Activate normal Task site and editable imports only after restrictions."""
    if not sys.flags.no_site:
        return
    if not os.path.isabs(environment):
        raise ValueError("Task environment activation requires its Host-selected root")
    # The bootstrap interpreter belongs to the sealed runtime. The Task's
    # executable is an environment-facing name only, never the interpreter
    # used to obtain the startup observation or import the trusted bootstrap.
    sys.executable = os.path.join(environment, "bin", "python")
    sys.prefix = sys.exec_prefix = environment
    # Trusted runtime and stdlib paths already precede the Task's import paths.
    # Retain ordinary cwd imports, including imports performed by a Task pth.
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.append(cwd)
    site.main()
    # A normal -c interpreter's empty entry follows later chdir calls. Keep
    # that behavior after site.main has normalized paths to absolute names.
    if cwd in sys.path:
        sys.path[sys.path.index(cwd)] = ""


def _await_binding() -> dict[str, object]:
    """Wait for the one binding the Host sends, or end with the spawning parent.

    The binding arrives as one descriptor over the private spawn endpoint and
    holds the Task's working directory, environment and Seatbelt profile.
    """
    # Only a macOS spare waits for a binding; kqueue exists nowhere else.
    if sys.platform != "darwin":
        os._exit(SPARE_UNBOUND_EXIT_CODE)
    parent = os.getppid()
    watch = select.kqueue()
    try:
        try:
            watch.control(
                [
                    select.kevent(
                        parent,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    ),
                    select.kevent(1, filter=select.KQ_FILTER_READ),
                ],
                0,
                0,
            )
        except ProcessLookupError:
            os._exit(SPARE_UNBOUND_EXIT_CODE)
        if os.getppid() != parent:
            os._exit(SPARE_UNBOUND_EXIT_CODE)
        while True:
            events = watch.control(None, 2, None)
            if any(event.filter == select.KQ_FILTER_PROC for event in events):
                # Nothing bound this spare; it holds no Task and leaves.
                os._exit(SPARE_UNBOUND_EXIT_CODE)
            if events:
                break
    finally:
        watch.close()
    descriptors = array.array("i")
    with socket.socket(fileno=os.dup(1)) as channel:
        payload, ancillary, flags, _ = channel.recvmsg(
            len(SPARE_BIND) + 1, socket.CMSG_SPACE(descriptors.itemsize)
        )
    for level, kind, data in ancillary:
        if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
            descriptors.frombytes(data[: len(data) - len(data) % descriptors.itemsize])
    if (
        payload != SPARE_BIND
        or len(descriptors) != 1
        or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
    ):
        os._exit(SPARE_UNBOUND_EXIT_CODE)
    with os.fdopen(descriptors[0], "rb") as source:
        binding = json.loads(source.read())
    if not isinstance(binding, dict):
        os._exit(SPARE_UNBOUND_EXIT_CODE)
    return binding


def _apply_seatbelt(profile: str) -> None:
    """Confine this process with the profile `sandbox-exec -p` would apply."""
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    apply = library.sandbox_init
    apply.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p)]
    apply.restype = ctypes.c_int
    error = ctypes.c_char_p()
    if apply(profile.encode(), 0, ctypes.byref(error)) != 0:
        sys.stderr.write(
            f"[sandbox] spare could not apply its Seatbelt profile: {error.value!r}\n"
        )
        sys.stderr.flush()
        os._exit(SPARE_UNBOUND_EXIT_CODE)


def bind_spare() -> None:
    """Hold the trusted runtime imported, unbound, until one Task's launch binds it.

    A spare is started with the Host-wide sandbox environment and no Task
    data. It imports what the bootstrap imports, then waits. The binding
    closes every descriptor beyond the standard streams, enters the Task's
    working directory and environment, and applies the Task's Seatbelt profile
    before anything else runs; only then does the spare export its view and
    run the bootstrap exactly as a launch under `sandbox-exec` does.
    """
    if sys.platform != "darwin":
        os._exit(SPARE_UNBOUND_EXIT_CODE)
    importlib.import_module(BOOTSTRAP_MODULE)
    # The bootstrap itself runs as __main__ after binding, as it does in every
    # other launch; only what it imports stays loaded.
    package_name, _, module_name = BOOTSTRAP_MODULE.rpartition(".")
    sys.modules.pop(BOOTSTRAP_MODULE, None)
    package = sys.modules.get(package_name)
    if package is not None:
        package.__dict__.pop(module_name, None)
    binding = _await_binding()
    for name in os.listdir("/dev/fd"):
        descriptor = int(name)
        if descriptor > 2:
            try:
                os.close(descriptor)
            except OSError:
                pass
    working_directory = binding.get("cwd")
    environment = binding.get("environment")
    profile = binding.get("profile")
    if (
        not isinstance(working_directory, str)
        or not isinstance(environment, dict)
        or not isinstance(profile, str)
    ):
        os._exit(SPARE_UNBOUND_EXIT_CODE)
    os.chdir(working_directory)
    os.environ.clear()
    os.environ.update({str(key): str(value) for key, value in environment.items()})
    # What the interpreter and its loaded modules read from the environment
    # when they started is read again from the Task's.
    time.tzset()
    tempfile.tempdir = None
    zoneinfo.reset_tzpath()
    _apply_seatbelt(profile)


def main() -> None:
    if not sys.flags.isolated or not sys.flags.no_site:
        raise RuntimeError("Trusted bootstrap requires isolated no-site startup")
    spare = len(sys.argv) == 3 and sys.argv[2] == SPARE_ARGUMENT
    if len(sys.argv) != (3 if spare else 2) or not os.path.isabs(sys.argv[1]):
        raise ValueError("Trusted bootstrap requires its actual sealed runtime root")
    sealed_runtime = sys.argv[1]
    if not spare:
        channel = export_initial_view()
    # This root was selected and verified by the Host's sealed runtime owner.
    # Its pth metadata is part of that immutable runtime, not the Task venv.
    sys.path.insert(0, sealed_runtime)
    site.addsitedir(sealed_runtime)
    try:
        found = importlib.util.find_spec(BOOTSTRAP_MODULE)
    except ImportError:
        found = None
    if found is None:
        raise SystemExit(RUNTIME_UNIMPORTABLE_EXIT_CODE)
    if spare:
        bind_spare()
        channel = export_initial_view()
    sys.argv = [BOOTSTRAP_MODULE, str(channel)]
    runpy.run_module(BOOTSTRAP_MODULE, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
