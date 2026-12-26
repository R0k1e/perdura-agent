from __future__ import annotations

import json
import sys

from perdura.primitive.startup_collection import (
    CollectionPause,
    hold_process_startup,
    release_process_startup,
)

# Importing the Host allocates the objects the process keeps; collecting them
# while they are built only rescans them.
with CollectionPause():
    from perdura.cli.app import main as run_cli
    from perdura.cli.commands.provider import declare_protocol_names
    from perdura.cli.composition.host import DefaultCliInvocationFactory
    from perdura.cli.composition.provider import builtin_protocol_names
    from perdura.infra.persistence.instance.upgrade_backup import UpgradeStartRefused
    from perdura.infra.runtime.instance_lock import InstanceLockUnavailable

_MINIMUM_PYTHON = (3, 13)


def _require_supported_python() -> None:
    current_info = tuple(sys.version_info[:3])
    if current_info >= _MINIMUM_PYTHON:
        return
    current = ".".join(str(part) for part in current_info)
    required = f"{_MINIMUM_PYTHON[0]}.{_MINIMUM_PYTHON[1]}"
    raise RuntimeError(
        "Perdura requires Python "
        f"{required}+ because sandbox shared memory depends on "
        f"multiprocessing.shared_memory.SharedMemory(track=...). current={current}"
    )


def main(argv: list[str] | None = None) -> int:
    _require_supported_python()
    hold_process_startup()
    try:
        return _run(argv)
    finally:
        release_process_startup()


def _run(argv: list[str] | None) -> int:
    declare_protocol_names(builtin_protocol_names())
    try:
        return run_cli(
            sys.argv[1:] if argv is None else argv,
            invocation_factory=DefaultCliInvocationFactory(),
        )
    except UpgradeStartRefused as error:
        print(json.dumps({"error": error.code, "message": str(error)}), file=sys.stderr)
        return 2
    except InstanceLockUnavailable as error:
        holder = error.diagnostic.current_holder
        if holder is not None and holder.stopping:
            message = (
                f"The Host (pid {holder.pid}) has been stopping for longer than "
                "a stop may take and still holds this Instance. End that "
                "process, then start again."
            )
        else:
            message = (
                "This Instance is already in use. Stop its Host before "
                "running an offline command. Configure a running Host in "
                "Dashboard Settings, or execute a Run with "
                "perdura run --connect <host-url> and its configured credentials."
            )
        print(
            json.dumps({"error": "INSTANCE_IN_USE", "message": message}),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
