"""Pause cyclic garbage collection while a process builds its long-lived state.

Importing and composing a Host allocates hundreds of thousands of objects that
live as long as the process; collections during that window rescan the growing
set and find nothing to free. The process holds one pause from its entry point
until it reaches steady state: a Host when it is ready, any other command as
soon as it is selected.
"""

from __future__ import annotations

import gc
from threading import RLock

_LOCK = RLock()
_holders = 0
_resume_enabled = False
_process_startup: CollectionPause | None = None


class CollectionPause:
    """One holder of the process-wide pause; collection resumes with the last."""

    def __init__(self) -> None:
        global _holders, _resume_enabled
        with _LOCK:
            if _holders == 0:
                _resume_enabled = gc.isenabled()
                gc.disable()
            _holders += 1
        self._released = False

    def __enter__(self) -> CollectionPause:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.resume()

    def resume(self) -> None:
        """Release this holder; a repeated call does nothing."""

        global _holders
        with _LOCK:
            if self._released:
                return
            self._released = True
            _holders -= 1
            if _holders == 0 and _resume_enabled:
                gc.enable()


def hold_process_startup() -> None:
    """Hold the pause that lasts until `release_process_startup`; once only."""

    global _process_startup
    with _LOCK:
        if _process_startup is None:
            _process_startup = CollectionPause()


def release_process_startup() -> None:
    """Release the process startup pause; nothing happens when none is held."""

    global _process_startup
    with _LOCK:
        pause, _process_startup = _process_startup, None
    if pause is not None:
        pause.resume()


def settle_process_startup() -> None:
    """End the startup pause of a ready Host and keep what startup built.

    The objects alive now are the Host's own, held until the process ends, so
    they leave the collector's generations instead of being rescanned by the
    first full collection a request would wait for. Nothing happens when this
    process holds no startup pause.
    """

    with _LOCK:
        if _process_startup is None:
            return
        gc.freeze()
    release_process_startup()


__all__ = [
    "CollectionPause",
    "hold_process_startup",
    "release_process_startup",
    "settle_process_startup",
]
