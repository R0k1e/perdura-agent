"""Shared LiteLLM imports, loaded by one in-flight owner on first use.

Importing this module does not import LiteLLM or tiktoken. The first caller
that needs either owns the import, including the process settings the service
applies before anyone observes the module. Concurrent callers join that
attempt. A failure is not published, and a later call may retry.
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
from types import ModuleType
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.plugins.builtin.litellm.endpoint import check_litellm_requests


class _Attempt:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.module: ModuleType | None = None
        self.error: BaseException | None = None


_lock = threading.Lock()
_published: ModuleType | None = None
_attempt: _Attempt | None = None


def _import_litellm_sdk() -> ModuleType:
    """Import LiteLLM and apply the process settings that must already hold.

    ``print_verbose`` writes to whatever stdout currently is. The CLI session
    command reserves stdout as a JSONL stream, so verbose stays off. The SDK
    prints nothing of its own to the Host terminal either: its debug banners
    are off, and its loggers lose the console handler the SDK gives them, so
    what they report reaches the process's own logging at its own level.
    Dropped request parameters are operator configuration and fail nothing.
    The callback lists stay empty so a late callback cannot run after shutdown.
    """

    before = set(sys.modules)
    try:
        litellm = importlib.import_module("litellm")
        tiktoken = importlib.import_module("tiktoken")
        importlib.import_module("litellm.litellm_core_utils.default_encoding")
        check_litellm_requests()
        tiktoken.get_encoding("o200k_base")
        litellm.set_verbose = False
        litellm.suppress_debug_info = True
        _route_sdk_loggers_to_process_logging(
            importlib.import_module("litellm._logging")
        )
        litellm.drop_params = True
        litellm.success_callback = []
        litellm.failure_callback = []
        litellm._async_success_callback = []
        litellm._async_failure_callback = []
        return litellm
    except BaseException:
        for name in list(sys.modules):
            if name not in before and (
                name == "litellm"
                or name.startswith("litellm.")
                or name == "tiktoken"
                or name.startswith("tiktoken.")
            ):
                sys.modules.pop(name, None)
        raise


_SDK_LOGGER_ATTRIBUTES = (
    "verbose_logger",
    "verbose_router_logger",
    "verbose_proxy_logger",
)


def _route_sdk_loggers_to_process_logging(sdk_logging: ModuleType) -> None:
    """Remove the SDK's console handler so its records propagate to the root.

    The SDK attaches one stream handler to each of its loggers on import,
    writing straight to the terminal whatever the process configured. Without
    it each record travels the standard logging tree, where the Host's own
    configuration decides whether and where it is written.
    """

    for attribute in _SDK_LOGGER_ATTRIBUTES:
        sdk_logger = getattr(sdk_logging, attribute)
        if not isinstance(sdk_logger, logging.Logger):
            raise TypeError(
                f"litellm._logging.{attribute} is a {type(sdk_logger).__name__}, "
                "not a logging.Logger"
            )
        for handler in tuple(sdk_logger.handlers):
            sdk_logger.removeHandler(handler)
        sdk_logger.propagate = True


def load_litellm_sdk() -> ModuleType:
    """Return the LiteLLM package, joining an import that is already in flight."""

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
            raise RuntimeError("LiteLLM import finished without a module")
        return attempt.module
    try:
        module = _import_litellm_sdk()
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
    """A LiteLLM name that imports the SDK on the first use that needs it."""

    def __init__(self, module: str, name: str | None) -> None:
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_value", None)
        object.__setattr__(self, "_ready", False)

    def resolve(self) -> object:
        if object.__getattribute__(self, "_ready"):
            return object.__getattribute__(self, "_value")
        load_litellm_sdk()
        imported = importlib.import_module(object.__getattribute__(self, "_module"))
        name = object.__getattribute__(self, "_name")
        value: object = imported if name is None else getattr(imported, name)
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "_ready", True)
        return value

    def __getattr__(self, name: str) -> object:
        return getattr(self.resolve(), name)

    def __call__(self, *args: object, **kwargs: object) -> object:
        resolved = self.resolve()
        if not isinstance(resolved, _Invocable):
            raise TypeError(
                f"LiteLLM binding resolved to a non-callable {type(resolved).__name__}"
            )
        return resolved(*args, **kwargs)

    def __setattr__(self, name: str, value: object) -> None:
        setattr(self.resolve(), name, value)

    def __delattr__(self, name: str) -> None:
        # The attribute lives on the resolved module. Patch cleanup deletes it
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
        module = object.__getattribute__(self, "_module")
        name = object.__getattribute__(self, "_name")
        return f"Deferred({module!r}, {name!r})"


def bind(module: str, name: str | None = None) -> Deferred:
    """One still-unloaded LiteLLM module or attribute."""

    if module != "litellm" and not module.startswith("litellm."):
        raise ValueError(f"not a LiteLLM import: {module}")
    return Deferred(module, name)


if TYPE_CHECKING:
    import litellm
    from litellm.llms.custom_httpx.http_handler import get_async_httpx_client
    from litellm.responses.sse_output_recovery import record_output_item_chunk
    from litellm.types.llms.openai import ResponsesAPIResponse
    from litellm.types.utils import LlmProviders
else:
    litellm = bind("litellm")
    get_async_httpx_client = bind(
        "litellm.llms.custom_httpx.http_handler", "get_async_httpx_client"
    )
    LlmProviders = bind("litellm.types.utils", "LlmProviders")
    ResponsesAPIResponse = bind("litellm.types.llms.openai", "ResponsesAPIResponse")
    record_output_item_chunk = bind(
        "litellm.responses.sse_output_recovery", "record_output_item_chunk"
    )

__all__ = [
    "Deferred",
    "LlmProviders",
    "ResponsesAPIResponse",
    "bind",
    "get_async_httpx_client",
    "litellm",
    "load_litellm_sdk",
    "record_output_item_chunk",
]
