"""The one place a process asks to outlive its parent by nothing.

``PR_SET_PDEATHSIG`` applies to the process that calls it, and so does a kqueue
watch on the parent's exit. That is the whole reason this is a leaf with two
callers rather than something a launcher does on a child's behalf: a live
process arms itself after exec, where the interpreter is whole. Arming a child
from inside a fork callback means running Python in a forked child of a threaded
process, which CPython documents as a way to deadlock before exec.

Linux delivers the signal from the kernel. macOS has no such request, but it
reports a process's exit to a kqueue, so a watcher thread waits for the parent's
exit and delivers the same signal. Both are armed by one call, and a caller
never branches on the platform.

Kept free of third-party imports so the process broker, which must stay small
and must not import the runtime, can use it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import functools
import os
import select
import sys
import threading
from collections.abc import Callable

_PR_SET_PDEATHSIG = 1


def arm_parent_death_signal(signal_number: int) -> bool:
    """Have ``signal_number`` sent here when this process's parent exits.

    Never call this between fork and exec. Returns whether the request is in
    force; a platform that provides neither facility reports ``False`` rather
    than implying a guarantee it does not provide.
    """

    if sys.platform == "linux":
        library = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        return bool(library.prctl(_PR_SET_PDEATHSIG, signal_number, 0, 0, 0) == 0)
    if sys.platform == "darwin":
        return _watch_parent_exit(signal_number)
    return False


if sys.platform == "darwin":

    def _watch_parent_exit(signal_number: int) -> bool:
        # Bound now, while nothing has replaced them: a Task sandbox later
        # patches the `os` functions Agent code may call, and the delivery must
        # not depend on what it is allowed.
        deliver = functools.partial(os.kill, os.getpid(), signal_number)
        parent = os.getppid()
        watch = select.kqueue()
        try:
            watch.control(
                [
                    select.kevent(
                        parent,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT,
                    )
                ],
                0,
                0,
            )
        except ProcessLookupError:
            watch.close()
            deliver()
            return True
        if os.getppid() != parent:
            # The parent exited between being named and being watched.
            watch.close()
            deliver()
            return True
        threading.Thread(
            target=_deliver_on_exit,
            args=(watch, deliver),
            name="parent-death",
            daemon=True,
        ).start()
        return True

    def _deliver_on_exit(watch: select.kqueue, deliver: Callable[[], None]) -> None:
        while not watch.control(None, 1, None):
            continue
        deliver()

else:

    def _watch_parent_exit(signal_number: int) -> bool:
        del signal_number
        return False


__all__ = ["arm_parent_death_signal"]
