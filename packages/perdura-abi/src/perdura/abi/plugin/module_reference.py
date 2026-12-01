"""Package-local names for admitted Plugin implementations."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from perdura.primitive.identities import PluginContentDigest, PluginName
from pydantic import BaseModel, ConfigDict, field_validator


def normalize_plugin_module(module: str) -> str:
    """Normalize a confined Python source name without resolving installed code."""

    if not module or module != module.strip() or "\\" in module:
        raise ValueError(f"Invalid package module: {module!r}")
    if "/" in module or module.endswith(".py"):
        path = PurePosixPath(module)
        if (
            path.is_absolute()
            or path.suffix != ".py"
            or any(part in {"", ".", ".."} for part in module.split("/"))
        ):
            raise ValueError(f"Invalid package source: {module!r}")
        if module == "dev.perdura/plugin.py":
            return module
        parts = (*path.parts[:-1], path.stem)
    else:
        parts = tuple(module.split("."))
    if not parts or not all(part.isidentifier() for part in parts):
        raise ValueError(f"Invalid package module: {module!r}")
    if len(parts) > 1 and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class PluginModulePackage(BaseModel):
    """An admitted package's immutable identity and held materialized source root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    content_digest: PluginContentDigest
    root: Path
    lease_lock: Path | None = None


class PluginCallableReference(BaseModel):
    """One package-local attribute, with no executable object in its document."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str
    attribute: str

    @field_validator("module")
    @classmethod
    def _module(cls, value: str) -> str:
        return normalize_plugin_module(value)

    @field_validator("attribute")
    @classmethod
    def _attribute(cls, value: str) -> str:
        if not value or not all(part.isidentifier() for part in value.split(".")):
            raise ValueError(f"Invalid package attribute: {value!r}")
        return value

    @classmethod
    def parse(cls, value: str) -> PluginCallableReference:
        module, separator, attribute = value.partition(":")
        if not separator:
            raise ValueError("A Plugin reference must be module:attribute")
        return cls(module=module, attribute=attribute)

    def as_string(self) -> str:
        return f"{self.module}:{self.attribute}"


def plugin_builtin_module_prefix(package: PluginModulePackage) -> str:
    """The source namespace used by a Builtin's own absolute imports."""

    source_name = str(package.name).removeprefix("tool-").replace("-", "_")
    return f"perdura.plugins.builtin.{source_name}"


def package_module_reference(
    package: PluginModulePackage, module: str, attribute: str
) -> PluginCallableReference:
    """Express an admitted source object's name relative to its owning package."""

    namespace = f"_perdura_plugin_{package.content_digest}"
    for prefix in (namespace, plugin_builtin_module_prefix(package)):
        if module == prefix:
            module = "__init__"
            break
        if module.startswith(prefix + "."):
            module = module[len(prefix) + 1 :]
            break
    if module == "__entrypoint__":
        module = "dev.perdura/plugin.py"
    return PluginCallableReference(module=module, attribute=attribute)


__all__ = [
    "PluginCallableReference",
    "PluginModulePackage",
    "normalize_plugin_module",
    "package_module_reference",
    "plugin_builtin_module_prefix",
]
