"""Refuse a blocking sleep and name the native ways to wait."""

from __future__ import annotations

from collections.abc import Callable

_REMEDY = (
    "Await asyncio.sleep(seconds) instead. To continue much later, subscribe a "
    "timer with events.source.timer.after(seconds) and let the code end."
)


class NotAvailableInCode(AttributeError):
    """A facade member the Agent may not use in its code.

    An ``AttributeError`` so ``hasattr`` and ``getattr(..., default)`` keep
    answering "absent" rather than raising.
    """

    def __init__(self, module: str, name: str) -> None:
        self.module = module
        self.member = name
        target = f"import {module}" if name == "import" else f"{module}.{name}"
        super().__init__(f"{target} is not available in code. {_REMEDY}")

    @property
    def agent_sentence(self) -> str:
        return f"AttributeError: {self}"


def refusing_getattr(
    module: str, refused: Callable[[str], bool]
) -> Callable[[str], object]:
    """A module ``__getattr__`` that refuses the names ``refused`` selects.

    Any other missing name keeps the ordinary ``AttributeError``.
    """

    def __getattr__(name: str) -> object:
        if refused(name):
            raise NotAvailableInCode(module, name)
        raise AttributeError(f"module {module!r} has no attribute {name!r}")

    return __getattr__


__all__ = ["NotAvailableInCode", "refusing_getattr"]
