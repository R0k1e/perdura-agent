"""Exec one workload only after its Host has acquired the launch identity."""

from __future__ import annotations

import os
import sys


def main() -> None:
    gate, status = int(sys.argv[1]), int(sys.argv[2])
    directory = None if sys.argv[3] == "-" else int(sys.argv[3])
    os.write(status, b"ready\n")
    try:
        if os.read(gate, 1) != b"x":
            raise RuntimeError("workload launch authority closed before confirmation")
        os.close(gate)
        if directory is not None:
            os.fchdir(directory)
            os.close(directory)
            directory = None
        os.setsid()
        os.set_inheritable(status, False)
        os.execvpe(sys.argv[4], sys.argv[4:], os.environ)
    except BaseException as error:
        os.write(
            status,
            type(error).__qualname__.encode()
            + b"\0"
            + str(error).encode("utf-8", errors="backslashreplace"),
        )
        os.close(status)
        raise SystemExit(127) from None
    finally:
        if directory is not None:
            os.close(directory)


if __name__ == "__main__":
    main()
