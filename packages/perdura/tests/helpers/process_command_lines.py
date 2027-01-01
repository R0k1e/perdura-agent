"""Read the command line of a process that may end at any moment."""

import psutil

_READS = 3


def command_line(process: psutil.Process) -> list[str] | None:
    """Its arguments, or `None` when it has ended or may not be read.

    On macOS psutil raises `SystemError` instead of `NoSuchProcess` when the
    process ends while its arguments are copied. Reading again then says that it
    has ended; a process that is still there and still cannot be read raises.
    """

    for attempt in range(1, _READS + 1):
        try:
            return process.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        except SystemError:
            if attempt == _READS and process.is_running():
                raise
    return None


__all__ = ["command_line"]
