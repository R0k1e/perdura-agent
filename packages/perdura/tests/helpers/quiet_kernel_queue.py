"""A kernel that watches directories and reports nothing, as where there is none."""

import select

import pytest

KERNEL_NOTIFICATIONS = hasattr(select, "kqueue")


def quiet_kernel_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the kernel take every watch and report none, where it offers them."""

    if not KERNEL_NOTIFICATIONS:
        return
    new_queue = select.kqueue

    class Quiet:
        def __init__(self) -> None:
            self._idle = new_queue()

        def fileno(self) -> int:
            return self._idle.fileno()

        def control(self, *_asked: object) -> list[object]:
            return []

        def close(self) -> None:
            self._idle.close()

    monkeypatch.setattr(select, "kqueue", Quiet)


__all__ = ["KERNEL_NOTIFICATIONS", "quiet_kernel_queue"]
