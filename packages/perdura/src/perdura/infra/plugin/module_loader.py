"""One process owner for executable modules of admitted Plugin packages."""

from __future__ import annotations

import atexit
import builtins
import os
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from importlib.machinery import ModuleSpec, SourceFileLoader
from pathlib import Path
from types import CodeType, ModuleType

from anyio import to_thread
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
    normalize_plugin_module,
    plugin_builtin_module_prefix,
)
from perdura.infra.runtime.instance_cache import hold_existing_cache_entry
from perdura.primitive.identities import PluginContentDigest
from pydantic import BaseModel

type _ModuleKey = tuple[PluginContentDigest, str]
type _ImportFunction = Callable[
    [
        str,
        Mapping[str, object] | None,
        Mapping[str, object] | None,
        Sequence[str] | None,
        int,
    ],
    ModuleType,
]


class _ProcessModules:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.modules: dict[_ModuleKey, Future[ModuleType]] = {}
        self.executing: dict[_ModuleKey, tuple[int, ModuleType]] = {}
        self.owners: dict[_ModuleKey, int] = {}
        self.waiting: dict[int, int] = {}
        self.roots: dict[PluginContentDigest, Future[_PackageRoot]] = {}
        # Every package root and lease lock this process has opened.
        self.files: set[str] = set()

    def close(self) -> None:
        with self.lock:
            pending_roots = tuple(self.roots.values())
        for pending in pending_roots:
            if pending.done() and pending.exception() is None:
                pending.result().resources.close()


class _PackageRoot:
    def __init__(self, package: PluginModulePackage, resources: ExitStack) -> None:
        self.package = package
        self.resources = resources
        self.users = 0
        self.has_executed_source = False


_PROCESS_MODULES = _ProcessModules()
atexit.register(_PROCESS_MODULES.close)


class _PackageSourceLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType:
        del fullname
        return self.source_to_code(self.get_data(self.path), self.path)


class PluginModuleLoader:
    """Resolve successful modules once per digest, joining concurrent attempts.

    Modules executing on the owner thread remain private. Parent packages can
    accept successful child imports while their own initializer is running;
    other threads join the parent's attempt before observing either object.
    """

    def __init__(self) -> None:
        self._lock = _PROCESS_MODULES.lock
        self._modules = _PROCESS_MODULES.modules
        self._executing = _PROCESS_MODULES.executing
        self._owners = _PROCESS_MODULES.owners
        self._waiting = _PROCESS_MODULES.waiting
        self._roots = _PROCESS_MODULES.roots
        self._files = _PROCESS_MODULES.files

    def owns_file(self, path: str) -> bool:
        """Whether a resolved path is a loaded package's file or lease lock."""

        return any(
            path == held or path.startswith(held + os.sep)
            for held in tuple(self._files)
        )

    def load_module(self, package: PluginModulePackage, module: str) -> ModuleType:
        with self._package_scope(package) as owner:
            loaded = self._load_module(owner.package, module)
            if getattr(loaded, "__file__", None) is not None:
                with self._lock:
                    owner.has_executed_source = True
            return loaded

    @contextmanager
    def _package_scope(self, package: PluginModulePackage) -> Iterator[_PackageRoot]:
        digest = package.content_digest
        while True:
            with self._lock:
                pending = self._roots.get(digest)
                owns_root = pending is None
                if pending is None:
                    pending = Future()
                    self._roots[digest] = pending
            if owns_root:
                resources = ExitStack()
                self._files.update(
                    os.path.realpath(held)
                    for held in (package.root, package.lease_lock)
                    if held is not None
                )
                try:
                    if package.lease_lock is not None:
                        resources.enter_context(
                            hold_existing_cache_entry(package.root, package.lease_lock)
                        )
                    root = _PackageRoot(package, resources)
                except BaseException as error:
                    resources.close()
                    with self._lock:
                        del self._roots[digest]
                    pending.set_exception(error)
                    raise
                pending.set_result(root)
            owner = pending.result()
            with self._lock:
                if self._roots.get(digest) is not pending:
                    continue
                owner.users += 1
                break
        failed = False
        try:
            yield owner
        except BaseException:
            failed = True
            raise
        finally:
            release = False
            with self._lock:
                owner.users -= 1
                if failed and owner.users == 0 and not owner.has_executed_source:
                    del self._roots[digest]
                    for key in tuple(self._modules):
                        cached = self._modules[key]
                        if (
                            key[0] != digest
                            or not cached.done()
                            or cached.exception() is not None
                        ):
                            continue
                        module = cached.result()
                        if sys.modules.get(module.__name__) is module:
                            del sys.modules[module.__name__]
                        del self._modules[key]
                    release = True
            if release:
                owner.resources.close()

    def _load_module(self, package: PluginModulePackage, module: str) -> ModuleType:
        local = normalize_plugin_module(module) if module else ""
        if local == "__init__":
            local = ""
        if "." in local and "/" not in local:
            parent = local.rpartition(".")[0]
            self._parent(package, parent)
        elif local:
            self._parent(package, "")
        key = (package.content_digest, local)
        with self._lock:
            pending = self._modules.get(key)
            owns_load = pending is None
            if pending is None:
                pending = Future()
                self._modules[key] = pending
                self._owners[key] = threading.get_ident()
        if not owns_load:
            return self._join(key, pending)
        try:
            loaded = self._execute(package, local)
        except BaseException as error:
            with self._lock:
                self._executing.pop(key, None)
                self._owners.pop(key, None)
                del self._modules[key]
            pending.set_exception(error)
            raise
        with self._lock:
            sys.modules[loaded.__name__] = loaded
            self._executing.pop(key, None)
            self._owners.pop(key, None)
        pending.set_result(loaded)
        return loaded

    def _join(self, key: _ModuleKey, pending: Future[ModuleType]) -> ModuleType:
        caller = threading.get_ident()
        with self._lock:
            owner = self._owners.get(key)
            next_owner = owner
            while next_owner is not None:
                if next_owner == caller:
                    raise ImportError(f"Circular Plugin import: {key[1]!r}")
                next_owner = self._waiting.get(next_owner)
            if owner is not None:
                self._waiting[caller] = owner
        try:
            return pending.result()
        finally:
            if owner is not None:
                with self._lock:
                    self._waiting.pop(caller, None)

    def resolve(
        self,
        package: PluginModulePackage,
        reference: str | PluginCallableReference,
    ) -> object:
        binding = (
            PluginCallableReference.parse(reference)
            if isinstance(reference, str)
            else reference
        )
        resolved: object = self.load_module(package, binding.module)
        for attribute in binding.attribute.split("."):
            resolved = getattr(resolved, attribute)
        return resolved

    async def prepare(
        self,
        package: PluginModulePackage,
        reference: str | PluginCallableReference,
    ) -> object:
        return await to_thread.run_sync(self.resolve, package, reference)

    def _parent(self, package: PluginModulePackage, local: str) -> ModuleType:
        with self._lock:
            executing = self._executing.get((package.content_digest, local))
        if executing is not None and executing[0] == threading.get_ident():
            return executing[1]
        return self.load_module(package, local)

    def _execute(self, package: PluginModulePackage, local: str) -> ModuleType:
        namespace = f"_perdura_plugin_{package.content_digest}"
        suffix = "__entrypoint__" if "/" in local else local
        name = f"{namespace}.{suffix}" if suffix else namespace
        root = package.root.resolve()
        source, is_package = _source(root, local)
        module = ModuleType(name)
        module.__package__ = name if is_package else name.rpartition(".")[0]
        module.__spec__ = ModuleSpec(name, loader=None, is_package=is_package)
        if is_package:
            # Package code imports through its bound importer. An ordinary path
            # finder must never create a second executable module authority.
            module.__path__ = []
        with self._lock:
            self._executing[(package.content_digest, local)] = (
                threading.get_ident(),
                module,
            )
        custom_builtins = dict(vars(builtins))
        custom_builtins["__import__"] = self._importer(package, module)
        module.__dict__["__builtins__"] = custom_builtins
        if source is not None:
            module.__file__ = str(source)
            source_loader = _PackageSourceLoader(name, str(source))
            module.__loader__ = source_loader
            module.__spec__ = ModuleSpec(name, source_loader, is_package=is_package)
            source_loader.exec_module(module)
            for value in tuple(vars(module).values()):
                if (
                    isinstance(value, type)
                    and issubclass(value, BaseModel)
                    and value.__module__ == name
                    and not value.__pydantic_complete__
                ):
                    value.model_rebuild(_types_namespace=vars(module))
        if local:
            parent_local, _, leaf = local.rpartition(".")
            if "/" in local:
                parent_local, leaf = "", "__entrypoint__"
            parent = self._parent(package, parent_local)
            setattr(parent, leaf, module)
        return module

    def _importer(
        self, package: PluginModulePackage, module: ModuleType
    ) -> _ImportFunction:
        namespace = f"_perdura_plugin_{package.content_digest}"
        own_prefix = plugin_builtin_module_prefix(package)

        def import_module(
            name: str,
            globals: Mapping[str, object] | None = None,
            locals: Mapping[str, object] | None = None,
            fromlist: Sequence[str] | None = (),
            level: int = 0,
        ) -> ModuleType:
            if level:
                current = str(module.__package__)
                ancestry = current.split(".")
                if level > len(ancestry):
                    raise ImportError("Plugin relative import escapes its package")
                base = ".".join(ancestry[: len(ancestry) - level + 1])
                qualified = f"{base}.{name}" if name else base
                if not (
                    qualified == namespace or qualified.startswith(namespace + ".")
                ):
                    raise ImportError("Plugin relative import escapes its package")
                local = qualified.removeprefix(namespace).removeprefix(".")
            elif name == namespace or name.startswith(namespace + "."):
                local = name.removeprefix(namespace).removeprefix(".")
            elif name == own_prefix or name.startswith(own_prefix + "."):
                local = name.removeprefix(own_prefix).removeprefix(".")
            elif _has_member_module(package.root, name):
                local = name
            else:
                return builtins.__import__(name, globals, locals, fromlist, level)
            with self._lock:
                executing = self._executing.get((package.content_digest, local))
            if (
                fromlist
                and executing is not None
                and executing[0] == threading.get_ident()
                and hasattr(executing[1], "__path__")
            ):
                imported = executing[1]
            else:
                imported = (
                    self._parent(package, local)
                    if not local
                    else self.load_module(package, local)
                )
            for attribute in fromlist or ():
                if attribute == "*" or hasattr(imported, attribute):
                    continue
                child = f"{local}.{attribute}" if local else attribute
                try:
                    loaded_child = self.load_module(package, child)
                except ModuleNotFoundError as error:
                    if error.name == child:
                        continue
                    raise
                setattr(imported, attribute, loaded_child)
            if fromlist or level:
                return imported
            return _absolute_import_root(name, imported)

        return import_module


def _source(root: Path, local: str) -> tuple[Path | None, bool]:
    if not local:
        initializer = root / "__init__.py"
        if not initializer.resolve().is_relative_to(root):
            raise ValueError("Plugin initializer escapes its package")
        return (initializer if initializer.is_file() else None), True
    if "/" in local:
        candidate = root / local
        is_package = False
    else:
        path = root.joinpath(*local.split("."))
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Plugin source escapes its package: {local!r}")
        initializer = path / "__init__.py"
        candidate = initializer if initializer.is_file() else path.with_suffix(".py")
        is_package = initializer.is_file()
        if path.is_dir() and not is_package:
            return None, True
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Plugin source escapes its package: {local!r}")
    if not resolved.is_file():
        raise ModuleNotFoundError(
            f"Plugin package has no module {local!r}",
            name=local,
        )
    return resolved, is_package


def _has_member_module(root: Path, module: str) -> bool:
    parts = module.split(".")
    if not all(part.isidentifier() for part in parts):
        return False
    candidate = root.joinpath(*parts)
    return candidate.with_suffix(".py").is_file() or candidate.is_dir()


def _absolute_import_root(name: str, imported: ModuleType) -> ModuleType:
    parts = name.split(".")
    if len(parts) == 1:
        return imported
    child = imported
    for index in range(len(parts) - 1, 0, -1):
        parent = ModuleType(".".join(parts[:index]))
        setattr(parent, parts[index], child)
        child = parent
    return child


PLUGIN_MODULE_LOADER = PluginModuleLoader()

__all__ = ["PLUGIN_MODULE_LOADER", "PluginModuleLoader"]
