"""One in-flight owner for the Feishu SDK import.

Importing this module does not import ``lark_oapi``. The first caller that
needs the SDK owns the import. Concurrent callers join that attempt and
observe its module or its failure. A failure is not published, and a later
call may retry.
"""

from __future__ import annotations

import importlib
import sys
import threading
from types import ModuleType
from typing import Protocol, runtime_checkable


class FeishuSdkNotInstalledError(ImportError):
    """The Feishu SDK is an on-demand Plugin dependency and is not installed."""


class _Attempt:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.module: ModuleType | None = None
        self.error: BaseException | None = None


_lock = threading.Lock()
_published: ModuleType | None = None
_attempt: _Attempt | None = None


def _import_feishu_sdk() -> ModuleType:
    """Import the SDK package. A failed attempt leaves no published module."""

    before = set(sys.modules)
    try:
        return importlib.import_module("lark_oapi")
    except ModuleNotFoundError as error:
        _forget_partial_import(before)
        if error.name != "lark_oapi":
            raise
        raise FeishuSdkNotInstalledError(
            "The Feishu SDK (lark-oapi) is not installed; install it with "
            "`perdura plugin-deps install feishu` and restart the Host"
        ) from error
    except BaseException:
        _forget_partial_import(before)
        raise


def _forget_partial_import(before: set[str]) -> None:
    for name in list(sys.modules):
        if name not in before and (
            name == "lark_oapi" or name.startswith("lark_oapi.")
        ):
            sys.modules.pop(name, None)


def load_feishu_sdk() -> ModuleType:
    """Return the SDK package, joining an import that is already in flight."""

    global _attempt, _published
    with _lock:
        if _published is not None:
            return _published
        if _attempt is not None:
            attempt = _attempt
            owner = False
        else:
            attempt = _Attempt()
            _attempt = attempt
            owner = True
    if not owner:
        attempt.event.wait()
        if attempt.error is not None:
            raise attempt.error
        if attempt.module is None:
            raise RuntimeError("Feishu SDK import finished without a module")
        return attempt.module
    try:
        module = _import_feishu_sdk()
    except BaseException as error:
        with _lock:
            attempt.error = error
            if _attempt is attempt:
                _attempt = None
        attempt.event.set()
        raise
    with _lock:
        attempt.module = module
        _published = module
        if _attempt is attempt:
            _attempt = None
    attempt.event.set()
    return module


@runtime_checkable
class _Invocable(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> object: ...


class Deferred:
    """A name that imports the SDK on the first use that needs it."""

    def __init__(self, dotted: str) -> None:
        object.__setattr__(self, "_dotted", dotted)
        object.__setattr__(self, "_value", None)
        object.__setattr__(self, "_ready", False)

    def resolve(self) -> object:
        if object.__getattribute__(self, "_ready"):
            return object.__getattribute__(self, "_value")
        value = _resolve_dotted(object.__getattribute__(self, "_dotted"))
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "_ready", True)
        return value

    def __getattr__(self, name: str) -> object:
        return getattr(self.resolve(), name)

    def __call__(self, *args: object, **kwargs: object) -> object:
        resolved = self.resolve()
        if not isinstance(resolved, _Invocable):
            raise TypeError(
                "Feishu SDK binding resolved to a non-callable "
                f"{type(resolved).__name__}"
            )
        return resolved(*args, **kwargs)

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.resolve(), name, value)

    def __delattr__(self, name: str) -> None:
        # The attribute lives on the resolved object. Patch cleanup deletes it
        # there, then writes the previous value back through ``__setattr__``.
        if name in object.__getattribute__(self, "__dict__"):
            object.__delattr__(self, name)
            return
        delattr(self.resolve(), name)

    def __eq__(self, other: object) -> bool:
        return bool(self.resolve() == other)

    def __hash__(self) -> int:
        return hash(self.resolve())

    def __repr__(self) -> str:
        return f"Deferred({object.__getattribute__(self, '_dotted')!r})"


def _resolve_dotted(dotted: str) -> object:
    package_module = load_feishu_sdk()
    if not dotted:
        return package_module
    parts = dotted.split(".")
    for length in range(len(parts), 0, -1):
        module_name = "lark_oapi." + ".".join(parts[:length])
        try:
            imported = importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        value: object = imported
        for part in parts[length:]:
            value = getattr(value, part)
        return value
    value = package_module
    for part in parts:
        value = getattr(value, part)
    return value


def package() -> Deferred:
    """The ``lark_oapi`` package, still unloaded."""

    return Deferred("")


def attr(dotted: str) -> Deferred:
    """One attribute path under ``lark_oapi``, still unloaded.

    ``dotted`` is relative to the package, for example ``api.im.v1.CreateMessageRequest``.
    """

    return Deferred(dotted)
